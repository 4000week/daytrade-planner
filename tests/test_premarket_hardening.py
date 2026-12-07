"""Round-3 hardening of the TW premarket fallback (reviewer round-2 notes + user decision Q2).

1 snapshot ordering   2 per-dataset sub-budgets   3 alert reason for an exhausted budget
4 two behaviours that had no test   5 disposal stocks (punish) are never taken from a snapshot.
Fully offline, fake clocks, no real Telegram."""
from datetime import datetime, timedelta

import pytest
from fakes import make_ctx
from test_premarket_budget import BUDGET, START, Clock, Transport, real_twse, seeded_service
from test_premarket_fallback import (CUTOFF, PARAMS, PREV, SNAP_AT, SYMS, TRADE, FakeTwse, good_history, make_svc,
                                     seed_snapshot, snapshot_rows)

from daytrade import calendar as cal, jobs
from daytrade.db import store
from daytrade.providers.alpaca import AlpacaDataProvider
from daytrade.providers.base import Deadline, ProviderError
from daytrade.providers.finnhub import FinnhubProvider
from daytrade.providers.fugle import FugleProvider
from daytrade.providers.service import (DATA_STALE_SNAPSHOT, TW_DATASET_BUDGET_WEIGHTS, TW_DATASET_ORDER,
                                        TW_PREMARKET_PROVIDER, LiveMarketData, RawCache)
from daytrade.tw.screener import screen


def at(h, m, day=(2026, 12, 2)):
    return datetime(*day, h, m, tzinfo=cal.TAIPEI)


def alert_codes(conn):
    return [(r["code"], r["severity"]) for r in conn.execute("SELECT code, severity FROM alert ORDER BY alert_id")]


# ------------------------------------------------------------------ 1. snapshot ordering

def _raw(tmp_path, when):
    conn = store.connect(tmp_path / "raw.sqlite3")
    store.init_db(conn, start_trade_date="2026-12-01", now=at(7, 0, (2026, 12, 1)))
    box = {"t": when}
    return RawCache(conn, lambda: box["t"]), box


def test_get_latest_orders_by_as_of_before_fetched_at(tmp_path):
    cache, box = _raw(tmp_path, at(8, 40, (2026, 12, 1)))
    cache.put(TW_PREMARKET_PROVIDER, "daytrade", PREV, {"ok": ["1101"], "suspended": []})
    box["t"] = at(8, 50)      # a LATER fetch of an OLDER date (a back-fill / manual re-run)
    cache.put(TW_PREMARKET_PROVIDER, "daytrade", "2026-11-30", {"ok": ["9999"], "suspended": []})
    snap = cache.get_latest(TW_PREMARKET_PROVIDER, "daytrade")
    assert snap["as_of"] == PREV and snap["payload"]["ok"] == ["1101"]


def test_get_latest_same_as_of_takes_the_latest_fetch(tmp_path):
    cache, box = _raw(tmp_path, at(8, 40, (2026, 12, 1)))
    cache.put(TW_PREMARKET_PROVIDER, "daytrade", PREV, {"ok": ["1101"], "suspended": []})
    box["t"] = at(8, 50, (2026, 12, 1))
    cache.put(TW_PREMARKET_PROVIDER, "daytrade", PREV, {"ok": ["1201"], "suspended": []})
    assert cache.get_latest(TW_PREMARKET_PROVIDER, "daytrade")["payload"]["ok"] == ["1201"]


def test_get_latest_accept_skips_a_newer_unusable_row(tmp_path):
    cache, box = _raw(tmp_path, at(8, 40, (2026, 12, 1)))
    cache.put(TW_PREMARKET_PROVIDER, "daytrade", PREV, {"ok": ["1101"], "suspended": []})
    box["t"] = at(8, 20)
    cache.put(TW_PREMARKET_PROVIDER, "daytrade", TRADE, {"ok": ["1201"], "suspended": []})
    assert cache.get_latest(TW_PREMARKET_PROVIDER, "daytrade")["as_of"] == TRADE
    snap = cache.get_latest(TW_PREMARKET_PROVIDER, "daytrade", accept=lambda s: s["as_of"] == PREV)
    assert snap["as_of"] == PREV
    assert cache.get_latest(TW_PREMARKET_PROVIDER, "daytrade", accept=lambda s: False) is None


def test_same_day_success_does_not_hide_the_previous_day_list_snapshot(tmp_path):
    """Probe from review round 2: an earlier same-day success used to mask the usable snapshot."""
    ctx, _ = make_ctx(tmp_path)
    s1, _, _ = make_svc(tmp_path, FakeTwse(history=good_history(PREV)), now=at(8, 40, (2026, 12, 1)), conn=ctx.conn)
    s1.tw_screen_input(PREV, cal.local_dt("TW", PREV, "08:30"), PARAMS)
    s2, _, _ = make_svc(tmp_path, FakeTwse(history=good_history()), now=at(8, 20), conn=ctx.conn)
    s2.tw_screen_input(TRADE, CUTOFF, PARAMS)
    s3, _, _ = make_svc(tmp_path, FakeTwse(history=good_history(), fail_left={"daytrade": 99}), now=at(8, 41),
                        conn=ctx.conn)
    inp = s3.tw_screen_input(TRADE, CUTOFF, PARAMS)
    assert inp.daytrade_set == set(SYMS)
    assert [a.code for a in inp.source_alerts] == [DATA_STALE_SNAPSHOT]


# ------------------------------------------------------------------ 2. per-dataset sub-budgets

def test_weights_cover_every_required_dataset():
    assert set(TW_DATASET_ORDER) == set(TW_DATASET_BUDGET_WEIGHTS)
    assert all(w > 0 for w in TW_DATASET_BUDGET_WEIGHTS.values())


class Burner(FakeTwse):
    """daytrade list hangs until whatever deadline is in force runs out (like a hanging socket)."""

    def __init__(self, clk, **kw):
        super().__init__(**kw)
        self.clk, self.svc, self.seen = clk, None, []

    def daytrade_list(self, trade_date):
        self.calls["daytrade"] += 1
        dl = self.svc.deadline
        self.seen.append(dl.seconds)
        self.clk.t = max(self.clk.t, dl.end)
        raise ProviderError("daytrade: timed out")


def test_hanging_daytrade_list_cannot_starve_the_other_datasets(tmp_path):
    clk = Clock()
    twse = Burner(clk, history=good_history())
    svc, _, _ = make_svc(tmp_path, twse)
    twse.svc = svc
    svc.sleep = clk.sleep
    inp = svc.tw_screen_input(TRADE, CUTOFF, PARAMS, deadline=Deadline(BUDGET, clock=clk.now))
    cap = BUDGET * TW_DATASET_BUDGET_WEIGHTS["daytrade"] / sum(
        TW_DATASET_BUDGET_WEIGHTS[d] for d in TW_DATASET_ORDER[1:])
    assert twse.seen == [cap] and clk.t == cap < BUDGET       # it burned only ITS share, once
    assert twse.calls["punish"] == 1 and twse.calls["notice"] == 1 and twse.calls["exright"] == 1
    assert inp.punish_set == set() and inp.notice_set == set() and inp.exright_set == set()
    assert inp.daytrade_set is None and any("時間額度" in n for n in inp.missing_notes)
    assert twse.svc.deadline is None


def test_unused_time_rolls_forward_and_caps_never_exceed_the_total(tmp_path):
    clk = Clock()
    svc, _, _ = make_svc(tmp_path, FakeTwse(history=good_history()))
    svc._overall = Deadline(BUDGET, clock=clk.now)
    caps = []
    for d in TW_DATASET_ORDER:
        sub = svc._sub_deadline(d)
        caps.append(sub.seconds)
        clk.t += sub.seconds             # worst case: every dataset burns its whole share
    assert clk.t <= BUDGET + 1e-9 and min(caps) >= BUDGET / 12
    assert caps[-1] == pytest.approx(caps[-2])      # equal weights, equal shares once history is out
    clk.t = 0                            # best case: nothing used -> later datasets get more
    assert svc._sub_deadline("exright").seconds == BUDGET * 2 / 2


@pytest.mark.parametrize("mode", ["timeout", "5xx", "conn"])
def test_real_provider_every_dataset_still_gets_requests_when_all_hang(tmp_path, mode):
    clk = Clock()
    twse = real_twse(clk, mode)
    svc, _ = seeded_service(tmp_path, twse, clk)
    urls = []
    orig = twse.http.session.get

    def spy(url, params=None, headers=None, timeout=None):
        urls.append(url)
        return orig(url, params=params, headers=headers, timeout=timeout)

    twse.http.session.get = spy
    svc.tw_screen_input(TRADE, CUTOFF, PARAMS, deadline=Deadline(BUDGET, clock=clk.now))
    assert clk.t <= BUDGET
    for part in ("TWTB4U", "announcement/punish", "announcement/notice", "TWT4"):
        assert any(part in u for u in urls), f"{mode}: no request for {part}: starved by an earlier dataset"


# ------------------------------------------------------------------ 3. alert says why (08:50)

def _run_prepare(tmp_path, twse, now, seed=()):
    ctx, clock = make_ctx(tmp_path)
    for ds, as_of in seed:
        seed_snapshot(ctx.conn, ds, as_of, SNAP_AT)
    ctx.data, _, _ = make_svc(tmp_path, twse, now=now, conn=ctx.conn)
    clock["t"] = now
    assert jobs.run_job(ctx, "TW", TRADE, "prepare") == "succeeded"
    return ctx


def test_budget_zero_alert_names_the_0850_deadline(tmp_path):
    twse = FakeTwse(history=good_history())
    ctx = _run_prepare(tmp_path, twse, at(8, 55))
    assert sum(twse.calls.values()) == 0           # budget 0: nothing was even tried
    row = ctx.conn.execute("SELECT severity, message, context_json FROM alert WHERE code='DATA_MISSING_DAILY'").fetchone()
    assert row["severity"] == "critical" and "08:50" in row["message"] and "截止" in row["message"]
    assert "08:50" in row["context_json"]
    box = ctx.conn.execute("SELECT payload_json FROM notification_outbox WHERE dedupe_key LIKE 'alert:DATA_MISSING%'"
                           ).fetchone()
    assert box is not None and "08:50" in box["payload_json"]
    assert ctx.notifier.sent == []                  # prepare only enqueues; nothing really sent


def test_budget_zero_with_snapshots_names_the_deadline_for_the_dataset_that_cannot_be_reused(tmp_path):
    twse = FakeTwse(history=good_history())
    ctx = _run_prepare(tmp_path, twse, at(8, 55),
                       seed=[("history", TRADE), ("daytrade", PREV)])
    msg = ctx.conn.execute("SELECT message FROM alert WHERE code='DATA_MISSING_DAILY'").fetchone()["message"]
    assert "處置股公告" in msg and "08:50" in msg


def test_full_budget_reason_mentions_budget_not_a_missed_deadline(tmp_path):
    twse = FakeTwse(history=None, daytrade=None)       # history never arrives, normal 08:40 start
    ctx = _run_prepare(tmp_path, twse, at(8, 40))
    msg = ctx.conn.execute("SELECT message FROM alert WHERE code='DATA_MISSING_DAILY'").fetchone()["message"]
    assert "重試 3 次仍取不到" in msg and "已到 08:50 截止時間" not in msg


# ------------------------------------------------------------------ 4a. _required_tw with an expired deadline

def _svc_with_expired_budget(tmp_path):
    svc, slept, conn = make_svc(tmp_path, FakeTwse(history=good_history()))
    svc._overall = Deadline(0, clock=lambda: 0.0)
    assert svc._overall.expired()
    return svc, slept, conn


def _boom():
    raise AssertionError("must not fetch once the deadline has expired")


def test_required_tw_expired_deadline_uses_the_snapshot_without_fetching_or_sleeping(tmp_path):
    svc, slept, conn = _svc_with_expired_budget(tmp_path)
    seed_snapshot(conn, "daytrade", PREV, SNAP_AT)
    stale, notes = [], []
    res = svc._required_tw("daytrade", TRADE, _boom, lambda r: r, lambda p: (set(p["ok"]), set(p["suspended"])),
                           stale, notes)
    assert res == (set(SYMS), set()) and slept == [] and notes == []
    assert [s["dataset"] for s in stale] == ["daytrade"]
    assert svc.deadline is svc._overall               # the dataset's own deadline is not left behind


@pytest.mark.parametrize("dataset", ["punish", "notice", "exright"])
def test_required_tw_expired_deadline_never_reuses_a_snapshot_for_never_reused_datasets(tmp_path, dataset):
    svc, slept, conn = _svc_with_expired_budget(tmp_path)
    seed_snapshot(conn, dataset, PREV, SNAP_AT)
    stale, notes = [], []
    assert svc._required_tw(dataset, TRADE, _boom, sorted, set, stale, notes) is None
    assert stale == [] and slept == [] and len(notes) == 1
    assert "沒有再嘗試抓取" in notes[0]


def test_required_tw_expired_deadline_without_snapshot_is_none(tmp_path):
    svc, slept, _ = _svc_with_expired_budget(tmp_path)
    stale, notes = [], []
    assert svc._required_tw("daytrade", TRADE, _boom, sorted, set, stale, notes) is None
    assert "沒有可用的前一交易日快照" in notes[0] and slept == []


# ------------------------------------------------------------------ 4b. no stale alert on an empty day

def test_no_stale_snapshot_alert_when_the_day_goes_empty(tmp_path):
    svc0, _, conn = make_svc(tmp_path, FakeTwse(history=good_history()))
    seed_snapshot(conn, "history", TRADE, at(8, 31))
    seed_snapshot(conn, "daytrade", PREV, SNAP_AT)
    twse = FakeTwse(history=good_history(), fail_left={"history": 99, "daytrade": 99, "notice": 99})
    svc, _, _ = make_svc(tmp_path, twse, conn=conn)
    inp = svc.tw_screen_input(TRADE, CUTOFF, PARAMS)
    assert inp.notice_set is None and inp.history and inp.daytrade_set == set(SYMS)   # snapshots WERE used...
    out = screen(inp, PARAMS)
    assert out.picks == [] and out.empty_reason == "DATA_MISSING_DAILY"
    assert [(a.code, a.severity) for a in out.alerts] == [("DATA_MISSING_DAILY", "critical")]   # ...but no stale alert


def test_no_stale_snapshot_alert_row_or_message_on_an_empty_day_end_to_end(tmp_path):
    twse = FakeTwse(history=good_history(), fail_left={"history": 99, "daytrade": 99, "exright": 99})
    ctx = _run_prepare(tmp_path, twse, at(8, 40), seed=[("history", TRADE), ("daytrade", PREV)])
    assert alert_codes(ctx.conn) == [("DATA_MISSING_DAILY", "critical")]
    assert ctx.conn.execute("SELECT COUNT(*) FROM notification_outbox WHERE dedupe_key LIKE '%STALE%'").fetchone()[0] == 0


# ------------------------------------------------------------------ 5. disposal stocks: never from a snapshot (Q2)

def test_punish_fetch_failure_goes_flat_even_with_a_perfect_previous_day_snapshot(tmp_path):
    svc0, _, conn = make_svc(tmp_path, FakeTwse(history=good_history()))
    seed_snapshot(conn, "history", TRADE, at(8, 31))
    seed_snapshot(conn, "daytrade", PREV, SNAP_AT)
    seed_snapshot(conn, "punish", PREV, SNAP_AT)                    # exists, must be ignored
    twse = FakeTwse(history=good_history(), punish={"1101"}, fail_left={"punish": 99})
    svc, slept, _ = make_svc(tmp_path, twse, conn=conn)
    inp = svc.tw_screen_input(TRADE, CUTOFF, PARAMS)
    out = screen(inp, PARAMS)
    assert inp.punish_set is None and twse.calls["punish"] == 3     # retried, then NOT replaced by the snapshot
    assert out.picks == [] and out.candidates == [] and out.empty_reason == "DATA_MISSING_DAILY"
    crit = [a for a in out.alerts if a.code == "DATA_MISSING_DAILY"]
    assert len(crit) == 1 and crit[0].severity == "critical" and "處置股公告" in crit[0].message
    assert not any(a.code == DATA_STALE_SNAPSHOT for a in out.alerts)


def test_punish_success_is_not_stored_as_a_snapshot(tmp_path):
    twse = FakeTwse(history=good_history(), punish={"1101"})
    svc, _, conn = make_svc(tmp_path, twse)
    inp = svc.tw_screen_input(TRADE, CUTOFF, PARAMS)
    assert inp.punish_set == {"1101"} and snapshot_rows(conn, "punish") == []


def test_punish_failure_end_to_end_plans_no_trade_and_raises_an_alert(tmp_path):
    ctx, clock = make_ctx(tmp_path)
    seed_snapshot(ctx.conn, "history", TRADE, at(8, 31))
    seed_snapshot(ctx.conn, "daytrade", PREV, SNAP_AT)
    seed_snapshot(ctx.conn, "punish", PREV, SNAP_AT)
    twse = FakeTwse(history=good_history(), punish={"1101"}, fail_left={"punish": 99})
    ctx.data, _, _ = make_svc(tmp_path, twse, conn=ctx.conn)
    clock["t"] = at(8, 40)
    assert jobs.run_job(ctx, "TW", TRADE, "prepare") == "succeeded"
    clock["t"] = at(8, 45)
    assert jobs.run_job(ctx, "TW", TRADE, "lock") == "succeeded"
    assert ctx.conn.execute("SELECT COUNT(*) FROM daily_order WHERE trade_date=?", (TRADE,)).fetchone()[0] == 0
    assert ctx.conn.execute("SELECT COUNT(*) FROM candidate WHERE trade_date=? AND selected=1", (TRADE,)
                            ).fetchone()[0] == 0
    assert alert_codes(ctx.conn) == [("DATA_MISSING_DAILY", "critical")]
    box = ctx.conn.execute("SELECT payload_json FROM notification_outbox WHERE dedupe_key LIKE 'alert:DATA_MISSING%'"
                           ).fetchone()
    assert box is not None and "處置股公告" in box["payload_json"]
    assert ctx.notifier.sent == []

