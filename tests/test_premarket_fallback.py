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


PREV = "2026-12-01"          # previous trading day of TRADE


def seed_snapshot(conn, dataset, as_of, fetched_at):
    """Store a last-good snapshot the way a successful earlier run would (via the same cache)."""
    svc, _, _ = make_svc(None, FakeTwse(history=good_history()), now=fetched_at, conn=conn)
    if dataset == "history":
        hist, names, used = good_history()
        payload = {"history": {s: [b.to_json() for b in bars] for s, bars in hist.items()}, "names": names,
                   "used": used}
    elif dataset == "daytrade":
        payload = {"ok": sorted(SYMS), "suspended": []}
    else:
        payload = []
    svc.cache.put(TW_PREMARKET_PROVIDER, dataset, as_of, payload)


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
    # notice / exright are never reused, so they are not stored
    assert {r["dataset"] for r in snapshot_rows(conn)} == {"history", "daytrade", "punish"}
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
    assert snapshot_rows(conn, "notice") == []
    assert not any(a.code == DATA_STALE_SNAPSHOT for a in inp.source_alerts)


def test_all_retries_fail_with_snapshot_uses_it_and_critical_alert(tmp_path):
    svc0, _, conn = make_svc(tmp_path, FakeTwse(history=good_history()))
    seed_snapshot(conn, "history", TRADE, datetime(2026, 12, 2, 8, 31, tzinfo=cal.TAIPEI))
    seed_snapshot(conn, "daytrade", PREV, SNAP_AT)
    seed_snapshot(conn, "punish", PREV, SNAP_AT)
    twse = FakeTwse(history=good_history(), fail_left={"history": 99, "daytrade": 99, "punish": 99})
    svc, slept, _ = make_svc(tmp_path, twse, conn=conn)
    inp = svc.tw_screen_input(TRADE, CUTOFF, PARAMS)
    out = screen(inp, PARAMS)
    assert [twse.calls[k] for k in ("history", "daytrade", "punish")] == [3, 3, 3]
    assert twse.calls["notice"] == 1 and twse.calls["exright"] == 1
    assert slept == [5.0, 15.0] * 3
    assert inp.daytrade_set == set(SYMS) and inp.history and inp.punish_set == set()
    stale = [a for a in out.alerts if a.code == DATA_STALE_SNAPSHOT]
    assert len(stale) == 1 and stale[0].severity == "critical"
    assert "資料可能過期" in stale[0].message
    assert "2026-12-01 08:41 台北" in stale[0].message and "2026-12-02 08:31 台北" in stale[0].message
    assert "注意股與除權息資料不沿用快照" in stale[0].message
    assert {s["dataset"] for s in stale[0].context["stale"]} == {"history", "daytrade", "punish"}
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
    seed_snapshot(ctx.conn, "history", TRADE, datetime(2026, 12, 2, 8, 31, tzinfo=cal.TAIPEI))
    seed_snapshot(ctx.conn, "daytrade", PREV, SNAP_AT)
    seed_snapshot(ctx.conn, "punish", PREV, SNAP_AT)
    twse_fail = FakeTwse(history=good_history(), fail_left={"history": 99, "daytrade": 99, "punish": 99})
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


# ---------------------------------------------------------------- snapshot reuse rules (issue 3)

def _snap(as_of, used0=None):
    return {"as_of": as_of, "payload": {"used": [used0]} if used0 else {}}


def test_list_snapshot_rejected_when_30_days_old(tmp_path):
    svc, _, _ = make_svc(tmp_path, FakeTwse(history=good_history()))
    for ds in ("daytrade", "punish"):
        assert not svc._snapshot_usable(ds, TRADE, _snap("2026-11-02"))
        assert not svc._snapshot_usable(ds, TRADE, _snap("2020-01-01"))


def test_list_snapshot_accepted_only_for_previous_trading_day(tmp_path):
    svc, _, _ = make_svc(tmp_path, FakeTwse(history=good_history()))
    for ds in ("daytrade", "punish"):
        assert svc._snapshot_usable(ds, TRADE, _snap(PREV))
        assert not svc._snapshot_usable(ds, TRADE, _snap("2026-11-30"))   # two trading days back
        assert not svc._snapshot_usable(ds, TRADE, _snap(TRADE))           # same day is not "previous"
        # Monday uses Friday's snapshot, not Sunday's or Thursday's
        assert svc._snapshot_usable(ds, "2026-12-07", _snap("2026-12-04"))
        assert not svc._snapshot_usable(ds, "2026-12-07", _snap("2026-12-03"))
        assert not svc._snapshot_usable(ds, "2026-12-07", _snap("2026-12-06"))


def test_notice_and_exright_snapshots_are_never_reused(tmp_path):
    svc, _, _ = make_svc(tmp_path, FakeTwse(history=good_history()))
    for ds in ("notice", "exright"):
        assert not svc._snapshot_usable(ds, TRADE, _snap(PREV))
        assert not svc._snapshot_usable(ds, TRADE, _snap(TRADE))


def test_history_snapshot_needs_previous_close(tmp_path):
    svc, _, _ = make_svc(tmp_path, FakeTwse(history=good_history()))
    assert svc._snapshot_usable("history", TRADE, _snap(TRADE, "2026-12-01"))
    assert svc._snapshot_usable("history", TRADE, _snap(PREV, "2026-12-01"))      # saved after the close
    assert not svc._snapshot_usable("history", TRADE, _snap(PREV, "2026-11-30"))  # saved before it
    assert svc._snapshot_usable("history", "2026-12-07", _snap("2026-12-05", "2026-12-04"))
    assert not svc._snapshot_usable("history", "2026-12-07", _snap("2026-12-04", "2026-12-03"))


def test_notice_exright_failure_ignores_snapshot_and_day_is_empty(tmp_path):
    svc0, _, conn = make_svc(tmp_path, FakeTwse(history=good_history()))
    for ds in ("notice", "exright"):          # even a perfectly dated row in the table is not read
        seed_snapshot(conn, ds, PREV, SNAP_AT)
    twse = FakeTwse(history=good_history(), fail_left={"notice": 99, "exright": 99})
    svc, slept, _ = make_svc(tmp_path, twse, conn=conn)
    inp = svc.tw_screen_input(TRADE, CUTOFF, PARAMS)
    out = screen(inp, PARAMS)
    assert inp.notice_set is None and inp.exright_set is None
    assert out.picks == [] and out.empty_reason == "DATA_MISSING_DAILY"
    msg = out.alerts[0].message
    assert "注意股公告" in msg and "除權息資料" in msg and "不沿用舊快照" in msg
    assert "過期名單" not in msg
    assert not any(a.code == DATA_STALE_SNAPSHOT for a in inp.source_alerts)


def test_month_old_list_snapshot_is_not_used_and_no_order_is_locked(tmp_path):
    """Regression for review issue 3: a 30-day-old snapshot used to let a disposed stock be locked."""
    ctx, clock = make_ctx(tmp_path)
    seed_snapshot(ctx.conn, "daytrade", "2026-11-02", datetime(2026, 11, 2, 8, 30, tzinfo=cal.TAIPEI))
    seed_snapshot(ctx.conn, "punish", "2026-11-02", datetime(2026, 11, 2, 8, 30, tzinfo=cal.TAIPEI))
    twse = FakeTwse(history=good_history(), punish={"1101"}, daytrade=({"1201"}, set()),
                    fail_left={"daytrade": 99, "punish": 99})
    ctx.data, _, _ = make_svc(tmp_path, twse, conn=ctx.conn)
    clock["t"] = datetime(2026, 12, 2, 8, 40, tzinfo=cal.TAIPEI)
    assert jobs.run_job(ctx, "TW", TRADE, "prepare") == "succeeded"
    clock["t"] = datetime(2026, 12, 2, 8, 45, tzinfo=cal.TAIPEI)
    assert jobs.run_job(ctx, "TW", TRADE, "lock") == "succeeded"
    assert ctx.conn.execute("SELECT COUNT(*) FROM daily_order WHERE trade_date=?", (TRADE,)).fetchone()[0] == 0
    assert ctx.conn.execute("SELECT COUNT(*) FROM alert WHERE code=?", (DATA_STALE_SNAPSHOT,)).fetchone()[0] == 0
    assert ctx.conn.execute("SELECT severity FROM alert WHERE code='DATA_MISSING_DAILY'").fetchone()[0] == "critical"
