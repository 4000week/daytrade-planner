"""Time budget, lease and cache-eviction behaviour of the TW premarket fetch.

Uses the REAL TwseProvider + HttpClient + RateLimiter with a fake transport and a fake clock;
nothing sleeps and nothing touches the network."""
from datetime import datetime, timedelta

import pytest
import requests
from fakes import make_ctx
from test_premarket_fallback import (CUTOFF, PARAMS, PREV, SNAP_AT, TRADE, FakeTwse, good_history, make_svc,
                                     seed_snapshot)

from daytrade import calendar as cal, jobs
from daytrade.db import store
from daytrade.providers.alpaca import AlpacaDataProvider
from daytrade.providers.base import Deadline, HttpClient
from daytrade.providers.finnhub import FinnhubProvider
from daytrade.providers.fugle import FugleProvider
from daytrade.providers.ratelimit import RateLimiter
from daytrade.providers.service import DATA_STALE_SNAPSHOT, LiveMarketData
from daytrade.providers.twse import TwseProvider
from daytrade.tw.screener import screen

BUDGET = jobs.TW_PREPARE_MAX_BUDGET_SECONDS
START = datetime(2026, 12, 2, 8, 40, tzinfo=cal.TAIPEI)


class Clock:
    def __init__(self):
        self.t = 0.0
        self.on_tick = None

    def now(self):
        return self.t

    def sleep(self, s):
        self.t += s
        self.tick()

    def tick(self):
        if self.on_tick:
            self.on_tick()


class Resp:
    def __init__(self, code, body=b"x"):
        self.status_code, self.content = code, body

    def json(self):
        raise ValueError("not json")


class Transport:
    """requests.Session stand-in. mode: 5xx | 429 | conn | timeout | 403."""

    def __init__(self, clk, mode):
        self.clk, self.mode = clk, mode
        self.requests = []   # (start time, timeout argument)

    def get(self, url, params=None, headers=None, timeout=None):
        self.requests.append((self.clk.t, timeout))
        self.clk.tick()
        if self.mode == "timeout":
            self.clk.t += timeout          # the request hangs for the whole timeout it was given
            raise requests.ReadTimeout("slow")
        if self.mode == "conn":
            raise requests.ConnectionError("down")
        return Resp({"5xx": 503, "429": 429, "403": 403}[self.mode])


def real_twse(clk, mode):
    twse = TwseProvider(today=TRADE)                      # default HttpClient: 5 attempts, backoff 4, timeout 30
    h = twse.http
    assert (h.max_attempts, h.backoff, h.timeout, h.limiter.min_interval) == (5, 4.0, 30.0, 2.5)
    h.session, h.sleep = Transport(clk, mode), clk.sleep
    h.limiter.clock, h.limiter.sleep = clk.now, clk.sleep
    return twse


def seeded_service(tmp_path, twse, clk):
    """Service over the real TwseProvider whose snapshots exist for every reusable dataset."""
    svc0, _, conn = make_svc(tmp_path, FakeTwse(history=good_history()))
    seed_snapshot(conn, "history", TRADE, datetime(2026, 12, 2, 8, 31, tzinfo=cal.TAIPEI))
    seed_snapshot(conn, "daytrade", PREV, SNAP_AT)
    seed_snapshot(conn, "punish", PREV, SNAP_AT)
    svc = LiveMarketData(conn=conn, twse=twse, yfp=object(), fugle=FugleProvider(""), finnhub=FinnhubProvider(""),
                         alpaca=AlpacaDataProvider("", ""), now_fn=lambda: START, sleep=clk.sleep)
    return svc, conn


@pytest.mark.parametrize("mode", ["5xx", "429", "conn", "timeout"])
def test_worst_case_never_exceeds_budget_and_falls_back_to_snapshot(tmp_path, mode):
    clk = Clock()
    twse = real_twse(clk, mode)
    svc, _ = seeded_service(tmp_path, twse, clk)
    dl = Deadline(BUDGET, clock=clk.now)
    inp = svc.tw_screen_input(TRADE, CUTOFF, PARAMS, deadline=dl)
    tr = twse.http.session
    assert clk.t <= BUDGET, f"{mode}: {clk.t}s > budget {BUDGET}s"
    assert tr.requests, "the fetch should have tried at least once"
    # no attempt starts at/after the deadline and no request is allowed to outlive it
    assert all(start < BUDGET and start + timeout <= BUDGET + 1e-9 for start, timeout in tr.requests)
    assert all(timeout <= 30.0 for _, timeout in tr.requests)
    # budget gone -> fell to the snapshot path immediately: stale lists reused, notice / exright left empty
    assert twse.http.deadline is None and svc.deadline is None
    assert inp.daytrade_set == {"1101", "1201"} and inp.history
    assert inp.notice_set is None and inp.exright_set is None
    out = screen(inp, PARAMS)
    assert out.picks == [] and out.empty_reason == "DATA_MISSING_DAILY"


@pytest.mark.parametrize("mode", ["5xx", "429", "conn", "timeout", "403"])
def test_small_budget_is_respected_exactly(tmp_path, mode):
    clk = Clock()
    twse = real_twse(clk, mode)
    svc, _ = seeded_service(tmp_path, twse, clk)
    svc.tw_screen_input(TRADE, CUTOFF, PARAMS, deadline=Deadline(20, clock=clk.now))
    assert clk.t <= 20
    assert all(start + timeout <= 20 + 1e-9 for start, timeout in twse.http.session.requests)


def test_zero_budget_makes_no_request_at_all(tmp_path):
    clk = Clock()
    twse = real_twse(clk, "5xx")
    svc, _ = seeded_service(tmp_path, twse, clk)
    inp = svc.tw_screen_input(TRADE, CUTOFF, PARAMS, deadline=Deadline(0, clock=clk.now))
    assert twse.http.session.requests == [] and clk.t == 0
    assert inp.daytrade_set == {"1101", "1201"}      # snapshot path right away


def test_no_deadline_keeps_old_behaviour_for_tools(tmp_path):
    clk = Clock()
    http = HttpClient(limiter=RateLimiter(2.5, clock=clk.now, sleep=clk.sleep), backoff=4.0, max_attempts=5,
                      sleep=clk.sleep)
    http.session = Transport(clk, "5xx")
    with pytest.raises(Exception):
        http.get_json("https://example.invalid/x")
    assert len(http.session.requests) == 5           # unbounded: all 5 attempts, as before


def test_budget_is_derived_from_the_schedule():
    f = jobs.tw_prepare_budget_seconds
    day = TRADE
    at = lambda hm: cal.local_dt("TW", day, hm)
    assert f(day, at("08:40")) == 600                # routine start: 08:40 -> stop 08:50
    assert f(day, at("07:30")) == 600                # early start is capped by the max budget
    assert f(day, at("08:45")) == 300                # late start leaves less
    assert f(day, at("08:55")) == 0 and f(day, at("09:10")) == 0
    # fetch budget + lease margin fits the lease, and 08:50 leaves 10 minutes before the open
    assert jobs.TW_PREPARE_MAX_BUDGET_SECONDS + jobs.LEASE_MARGIN_SECONDS <= jobs.DEFAULT_LEASE_SECONDS
    assert cal.local_dt("TW", day, "09:00") - cal.local_dt("TW", day, jobs.TW_PREPARE_HARD_STOP) == timedelta(minutes=10)


def test_prepare_passes_the_budget_to_the_data_service(tmp_path):
    from fakes import set_tw_day
    ctx, clock = make_ctx(tmp_path)
    set_tw_day(ctx.data, TRADE, ["1101", "1201"])
    clock["t"] = START
    assert jobs.run_job(ctx, "TW", TRADE, "prepare") == "succeeded"
    dl = ctx.data.deadlines[0]
    assert isinstance(dl, Deadline) and dl.seconds == 600


@pytest.mark.parametrize("mode", ["5xx", "timeout"])
def test_lease_cannot_expire_while_prepare_still_runs(tmp_path, mode):
    ctx, clock = make_ctx(tmp_path)
    clk = Clock()
    ctx.now = lambda: START + timedelta(seconds=clk.t)
    ctx.monotonic = clk.now
    twse = real_twse(clk, mode)
    ctx.data = LiveMarketData(conn=ctx.conn, twse=twse, yfp=object(), fugle=FugleProvider(""),
                              finnhub=FinnhubProvider(""), alpaca=AlpacaDataProvider("", ""),
                              now_fn=ctx.now, sleep=clk.sleep)
    seen = []

    def second_run_attempts():          # a retried routine firing while the first run is still fetching
        seen.append(store.acquire_job(ctx.conn, "TW", TRADE, "prepare", ctx.now(), jobs.DEFAULT_LEASE_SECONDS))

    clk.on_tick = second_run_attempts
    assert jobs.run_job(ctx, "TW", TRADE, "prepare") == "succeeded"
    assert clk.t <= BUDGET
    assert len(seen) > 5 and set(seen) == {"busy"}
    # the job (budget + a generous 300s for screening/DB) ends before its lease would
    assert clk.t + jobs.LEASE_MARGIN_SECONDS <= jobs.DEFAULT_LEASE_SECONDS
    row = ctx.conn.execute("SELECT status, lease_until FROM job_run WHERE job_key=?",
                           (f"TW:{TRADE}:prepare",)).fetchone()
    assert row["status"] == "succeeded" and row["lease_until"] is None


# ---------------------------------------------------------------- unusable answers must be refetched (issue 2)

class SeqTransport:
    """Real HttpClient transport: returns the queued JSON bodies one by one and counts calls."""

    def __init__(self, bodies):
        self.bodies, self.calls = list(bodies), 0

    def get(self, url, params=None, headers=None, timeout=None):
        self.calls += 1
        body = self.bodies.pop(0) if len(self.bodies) > 1 else self.bodies[0]
        r = Resp(200, b"{}")
        r.json = lambda: body
        return r


def twse_with(bodies, today=TRADE, raw=None):
    http = HttpClient(backoff=0.0, max_attempts=1, sleep=lambda s: None)
    http.session = SeqTransport(bodies)
    return TwseProvider(http=http, raw=raw, today=today), http.session


def service_for(tmp_path, twse):
    svc, slept, conn = make_svc(tmp_path, twse)
    return svc, slept


def test_wrong_date_daytrade_list_is_refetched_on_retry(tmp_path):
    wrong = [{"Date": "1151201", "Code": "1101"}]        # 2026-12-01: today's list is not published yet
    right = [{"Date": "1151202", "Code": "1201"}]
    twse, tr = twse_with([wrong, right])
    svc, slept = service_for(tmp_path, twse)
    res = svc._required_tw("daytrade", TRADE, lambda: twse.daytrade_list(TRADE),
                           lambda r: {"ok": sorted(r[0]), "suspended": sorted(r[1])},
                           lambda p: (set(p["ok"]), set(p["suspended"])), [])
    assert tr.calls == 2 and slept == [5.0]
    assert res == ({"1201"}, set())


def test_stat_not_ok_punish_and_notice_are_refetched_on_retry(tmp_path):
    bad = {"stat": "很抱歉，目前查詢無資料"}
    punish_ok = {"stat": "OK", "fields": ["證券代號", "處置起迄時間"], "data": []}
    notice_ok = {"stat": "OK", "fields": ["證券代號"], "data": [["1101"]]}
    for name, ok, fn in (("punish", punish_ok, "punish_set"), ("notice", notice_ok, "notice_set")):
        twse, tr = twse_with([bad, ok], today="2026-12-10")      # past date: raw cache would also apply
        svc, slept = service_for(tmp_path, twse)
        res = svc._required_tw(name, TRADE, lambda: getattr(twse, fn)(TRADE), sorted, set, [])
        assert tr.calls == 2 and slept == [5.0], name
        assert res is not None, name


def test_exright_unusable_then_ok_is_refetched(tmp_path):
    bad = {"stat": "系統忙碌"}
    ok = {"stat": "OK", "fields": ["資料日期", "股票代號"], "data": [["1151202", "1101"]]}
    twse, tr = twse_with([bad, ok])
    svc, slept = service_for(tmp_path, twse)
    res = svc._required_tw("exright", TRADE, lambda: twse.exright_set(TRADE), sorted, set, [])
    assert tr.calls == 2 and res == {"1101"}


def test_unusable_answer_is_not_replayed_from_the_raw_cache(tmp_path):
    from daytrade.providers.service import RawCache
    conn = store.connect(tmp_path / "raw.sqlite3")
    store.init_db(conn, start_trade_date="2026-12-01", now=datetime(2026, 12, 1, 7, tzinfo=cal.TAIPEI))
    raw = RawCache(conn, lambda: START)
    bad = {"stat": "很抱歉，目前查詢無資料"}
    ok = {"stat": "OK", "fields": ["證券代號"], "data": [["1101"]]}
    twse, tr = twse_with([bad, ok], today="2026-12-10", raw=raw)
    assert twse.notice_set(TRADE) is None and tr.calls == 1
    assert twse.notice_set(TRADE) == {"1101"} and tr.calls == 2
    assert twse.notice_set(TRADE) == {"1101"} and tr.calls == 2       # usable answers are still cached
