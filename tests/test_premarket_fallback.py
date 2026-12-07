"""TW premarket retry + last-good snapshot fallback. Fully offline, no real Telegram."""
from datetime import datetime

from conftest import tw_history
from fakes import make_ctx

from daytrade import calendar as cal, config as cfg, jobs
from daytrade.db import store
from daytrade.providers.alpaca import AlpacaDataProvider
from daytrade.providers.base import ProviderError
from daytrade.providers.finnhub import FinnhubProvider
from daytrade.providers.fugle import FugleProvider
from daytrade.providers.service import (DATA_STALE_SNAPSHOT, LiveMarketData, TW_PREMARKET_PROVIDER,
                                        TW_PREMARKET_RETRY_BACKOFFS, format_snapshot_time)
from daytrade.tw.screener import screen

TRADE = "2026-12-02"
CUTOFF = cal.local_dt("TW", TRADE, "08:30")
PARAMS = cfg.default_params("TW")
SYMS = ["1101", "1201"]
SNAP_AT = datetime(2026, 12, 1, 8, 41, tzinfo=cal.TAIPEI)


def good_history(trade_date=TRADE, symbols=None):
    symbols = symbols or SYMS
    hist = {s: tw_history(trade_date=trade_date) for s in symbols}
    names = {s: f"測試{s}" for s in symbols}
    used = [b.date for b in hist[symbols[0]]]
    return hist, names, used


class FakeTwse:
    def __init__(self, history=None, daytrade=None, punish=None, notice=None, exright=None,
                 fail_left=None, raise_on_fail=True):
        self._history = history
        self._daytrade = (set(SYMS), set()) if daytrade is None else daytrade
        self._punish = set() if punish is None else punish
        self._notice = set() if notice is None else notice
        self._exright = set() if exright is None else exright
        self.calls = {k: 0 for k in ("history", "daytrade", "punish", "notice", "exright")}
        if fail_left == "always":
            self.fail_left = {k: 99 for k in self.calls}
        else:
            self.fail_left = dict(fail_left or {})
        self.raise_on_fail = raise_on_fail

    def _maybe_fail(self, key, otherwise):
        self.calls[key] += 1
        if self.fail_left.get(key, 0) > 0:
            self.fail_left[key] -= 1
            if self.raise_on_fail:
                raise ProviderError(f"{key} failed")
            return None
        if otherwise is None and key == "history":
            raise ProviderError("no history")
        return otherwise

    def history(self, trade_date, n_days=21):
        return self._maybe_fail("history", self._history)

    def daytrade_list(self, trade_date):
        return self._maybe_fail("daytrade", self._daytrade)

    def punish_set(self, trade_date):
        return self._maybe_fail("punish", self._punish)

    def notice_set(self, trade_date):
        return self._maybe_fail("notice", self._notice)

    def exright_set(self, trade_date):
        return self._maybe_fail("exright", self._exright)

    def t86(self, d):
        return None

    def industry(self):
        return None


def make_svc(tmp_path, twse, now=None, conn=None):
    now = now or datetime(2026, 12, 2, 8, 30, tzinfo=cal.TAIPEI)
    if conn is None:
        conn = store.connect(tmp_path / "pm.sqlite3")
        store.init_db(conn, start_trade_date="2026-12-01", now=datetime(2026, 12, 1, 7, tzinfo=cal.TAIPEI))
    slept = []
    svc = LiveMarketData(
        conn=conn, twse=twse, yfp=object(), fugle=FugleProvider(""),
        finnhub=FinnhubProvider(""), alpaca=AlpacaDataProvider("", ""),
        now_fn=lambda: now, sleep=slept.append)
    return svc, slept, conn


def snapshot_rows(conn, dataset=None):
    q = "SELECT dataset, as_of, fetched_at, payload FROM raw_source_snapshot WHERE provider=?"
    args = [TW_PREMARKET_PROVIDER]
    if dataset:
        q += " AND dataset=?"
        args.append(dataset)
    return conn.execute(q + " ORDER BY dataset, fetched_at", args).fetchall()


def test_format_snapshot_time_is_taipei():
    assert format_snapshot_time("2026-12-01T08:41:00+08:00") == "2026-12-01 08:41 台北"
    # stored UTC should still display as Taipei
    assert format_snapshot_time("2026-12-01T00:41:00+00:00") == "2026-12-01 08:41 台北"


def test_success_saves_snapshot(tmp_path):
    twse = FakeTwse(history=good_history())
    svc, slept, conn = make_svc(tmp_path, twse)
    inp = svc.tw_screen_input(TRADE, CUTOFF, PARAMS)
    out = screen(inp, PARAMS)
    assert slept == []
    assert twse.calls["history"] == 1 and twse.calls["daytrade"] == 1
    assert inp.daytrade_set == set(SYMS)
    assert {r["dataset"] for r in snapshot_rows(conn)} == {"history", "daytrade", "punish", "notice", "exright"}
    assert all(r["as_of"] == TRADE and r["fetched_at"].startswith("2026-12-02T08:30:00") for r in snapshot_rows(conn))
    assert not any(a.code == DATA_STALE_SNAPSHOT for a in out.alerts)
    assert len(out.picks) == 2


def test_transient_failure_then_success_after_retry(tmp_path):
    twse = FakeTwse(history=good_history(), fail_left={"daytrade": 1})
    svc, slept, conn = make_svc(tmp_path, twse)
    inp = svc.tw_screen_input(TRADE, CUTOFF, PARAMS)
    out = screen(inp, PARAMS)
    assert twse.calls["daytrade"] == 2
    assert slept == [5.0]
    assert inp.daytrade_set == set(SYMS)
    assert snapshot_rows(conn, "daytrade")
    assert not any(a.code == DATA_STALE_SNAPSHOT for a in out.alerts)
    assert len(out.picks) == 2


def test_transient_none_then_success_uses_both_backoffs_when_needed(tmp_path):
    twse = FakeTwse(history=good_history(), fail_left={"notice": 2}, raise_on_fail=False)
    svc, slept, conn = make_svc(tmp_path, twse)
    inp = svc.tw_screen_input(TRADE, CUTOFF, PARAMS)
    assert twse.calls["notice"] == 3
    assert slept == list(TW_PREMARKET_RETRY_BACKOFFS)
    assert inp.notice_set == set()
    assert snapshot_rows(conn, "notice")
    assert not any(a.code == DATA_STALE_SNAPSHOT for a in inp.source_alerts)


def test_all_retries_fail_with_snapshot_uses_it_and_critical_alert(tmp_path):
    twse_ok = FakeTwse(history=good_history())
    svc, _, conn = make_svc(tmp_path, twse_ok, now=SNAP_AT)
    assert screen(svc.tw_screen_input(TRADE, CUTOFF, PARAMS), PARAMS).picks  # persist last-good snapshots

    twse_fail = FakeTwse(history=good_history(), fail_left="always")
    svc2, slept, _ = make_svc(tmp_path, twse_fail, now=datetime(2026, 12, 2, 8, 30, tzinfo=cal.TAIPEI), conn=conn)
    inp = svc2.tw_screen_input(TRADE, CUTOFF, PARAMS)
    out = screen(inp, PARAMS)
    assert all(twse_fail.calls[k] == 3 for k in twse_fail.calls)
    assert slept == [5.0, 15.0] * 5
    assert inp.daytrade_set == set(SYMS)
    assert inp.history and inp.punish_set == set()
    stale = [a for a in out.alerts if a.code == DATA_STALE_SNAPSHOT]
    assert len(stale) == 1 and stale[0].severity == "critical"
    assert "資料可能過期" in stale[0].message
    assert "2026-12-01 08:41 台北" in stale[0].message
    assert len(stale[0].context["stale"]) == 5
    assert len(out.picks) == 2


def test_all_retries_fail_without_snapshot_is_empty_data_missing(tmp_path):
    twse = FakeTwse(history=None, daytrade=None)
    svc, slept, conn = make_svc(tmp_path, twse)
    inp = svc.tw_screen_input(TRADE, CUTOFF, PARAMS)
    out = screen(inp, PARAMS)
    assert inp.history == {} and inp.daytrade_set is None
    assert slept == [5.0, 15.0]  # history fails first, early return
    assert twse.calls["history"] == 3 and twse.calls["daytrade"] == 0
    assert snapshot_rows(conn) == []
    assert out.picks == [] and out.empty_reason == "DATA_MISSING_DAILY"
    assert out.alerts[0].severity == "critical" and out.alerts[0].code == "DATA_MISSING_DAILY"
    assert not any(a.code == DATA_STALE_SNAPSHOT for a in out.alerts)


def test_stale_snapshot_enqueued_on_existing_telegram_path(tmp_path):
    ctx, clock = make_ctx(tmp_path)
    twse_ok = FakeTwse(history=good_history())
    svc, _, _ = make_svc(tmp_path, twse_ok, now=SNAP_AT, conn=ctx.conn)
    svc.tw_screen_input(TRADE, CUTOFF, PARAMS)

    twse_fail = FakeTwse(history=good_history(), fail_left="always")
    live, _, _ = make_svc(tmp_path, twse_fail, now=datetime(2026, 12, 2, 8, 30, tzinfo=cal.TAIPEI), conn=ctx.conn)
    ctx.data = live
    clock["t"] = CUTOFF
    assert jobs.run_job(ctx, "TW", TRADE, "prepare") == "succeeded"
    row = ctx.conn.execute("SELECT severity, message, code FROM alert WHERE code=?",
                           (DATA_STALE_SNAPSHOT,)).fetchone()
    assert row["severity"] == "critical" and "2026-12-01 08:41 台北" in row["message"]
    box = ctx.conn.execute(
        "SELECT dedupe_key, payload_json FROM notification_outbox WHERE dedupe_key LIKE ?",
        ("alert:%DATA_STALE_SNAPSHOT%",)).fetchone()
    assert box is not None and "資料可能過期" in box["payload_json"]
    # prepare only enqueues; nothing is sent on the real Telegram channel
    assert ctx.notifier.sent == []
