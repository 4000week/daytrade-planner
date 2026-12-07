import json
from datetime import datetime
from decimal import Decimal as D

import pytest
from conftest import session_bars
from fakes import FakeData, make_ctx, run_day, set_tw_day, us_symbol

from daytrade import calendar as cal
from daytrade import jobs, ledger
from daytrade.db import store
from daytrade.types import DailyBar


def pd(ctx, market, d):
    return ctx.conn.execute("SELECT * FROM pool_daily WHERE pool_id=? AND trade_date=?",
                            (store.POOL_IDS[market], d)).fetchone()


def outbox_keys(ctx):
    return [r[0] for r in ctx.conn.execute("SELECT dedupe_key FROM notification_outbox ORDER BY dedupe_key")]


def test_A12_tw_single_candidate_no_trade(tmp_path):
    """A12: one TW candidate -> no_trade, no_trade message says 候選不足 2 檔."""
    ctx, clock = make_ctx(tmp_path)
    set_tw_day(ctx.data, "2026-12-02", ["1101"])
    run_day(ctx, clock, "TW", "2026-12-02")
    row = pd(ctx, "TW", "2026-12-02")
    assert row["status"] == "no_trade" and row["no_trade_reason"] == "EMPTY_DAY_INSUFFICIENT_PICKS"
    assert row["equity_close_x100"] == row["equity_open_x100"] == 100_000_000
    m = ctx.conn.execute("SELECT * FROM notification_outbox WHERE kind='no_trade'").fetchone()
    assert "候選不足 2 檔" in m["payload_json"] and m["status"] == "sent"
    assert ctx.conn.execute("SELECT COUNT(*) FROM daily_order").fetchone()[0] == 0


def test_A12a_us_one_pick_half_position(tmp_path):
    """A12a: US single pick -> w=0.5, B=15,000.00, reserved 15,000.00, 半倉 in message, half_position_days+1."""
    ctx, clock = make_ctx(tmp_path)
    d = "2026-12-01"
    ctx.data.us[d] = [us_symbol("AAA", d), us_symbol("BBB", d, catalyst="no")]
    ctx.data.bars[("US", "AAA", d, "1m")] = session_bars("US", d, "102.5")
    ctx.data.official[("US", "AAA", d)] = DailyBar(d, D("102.5"), D("102.6"), D("102.4"), D("102.5"))
    run_day(ctx, clock, "US", d)
    o = ctx.conn.execute("SELECT * FROM daily_order").fetchone()
    assert o["budget_x100"] == 1_500_000 and o["position_ratio"] == "0.5"
    assert o["buy_limit_price"] == "101.80" and o["target_sell_price"] == "103.84"
    row = pd(ctx, "US", d)
    assert row["reserved_cash_x100"] == 1_500_000 and row["allocation_ratio"] == "0.5"
    pre = ctx.conn.execute("SELECT payload_json FROM notification_outbox WHERE kind='pre_market'").fetchone()[0]
    assert "採半倉" in pre and "US$15,000.00" in pre
    st = ctx.conn.execute("SELECT half_position_days FROM strategy_stats_daily").fetchone()
    assert st[0] == 1


def test_A12b_us_zero_candidates_no_trade(tmp_path):
    """A12b: no US candidate -> no_trade message."""
    ctx, clock = make_ctx(tmp_path)
    d = "2026-12-01"
    ctx.data.us[d] = [us_symbol("AAA", d, pm_change="0.06")]
    run_day(ctx, clock, "US", d)
    assert pd(ctx, "US", d)["status"] == "no_trade"
    assert "US:2026-12-01:no_trade" in outbox_keys(ctx)


def test_A12c_A12d_tw_two_and_three_picks(tmp_path):
    ctx, clock = make_ctx(tmp_path)
    set_tw_day(ctx.data, "2026-12-02", ["1101", "1201"])
    set_tw_day(ctx.data, "2026-12-03", ["1101", "1201", "1301"])
    run_day(ctx, clock, "TW", "2026-12-02")
    run_day(ctx, clock, "TW", "2026-12-03")
    b2 = {r[0] for r in ctx.conn.execute("SELECT position_ratio FROM daily_order WHERE trade_date='2026-12-02'")}
    b3 = [r[0] for r in ctx.conn.execute("SELECT budget_x100 FROM daily_order WHERE trade_date='2026-12-03'")]
    assert b2 == {"0.5"}
    e = pd(ctx, "TW", "2026-12-03")["equity_open_x100"]
    assert all(b == (e // 3) // 100 * 100 for b in b3)


def test_A16_three_day_compounding(tmp_path):
    """A16: each day's opening equity equals the previous day's closing equity (incl. idle cash)."""
    ctx, clock = make_ctx(tmp_path)
    days = ["2026-12-02", "2026-12-03", "2026-12-04"]
    set_tw_day(ctx.data, days[0], ["1101", "1201"], {"1101": "tp", "1201": "close"}, close="98")
    set_tw_day(ctx.data, days[1], ["1101", "1201"], {"1101": "tp", "1201": "tp"})
    set_tw_day(ctx.data, days[2], ["1101", "1201", "1301"], {"1301": "none"})
    for d in days:
        run_day(ctx, clock, "TW", d)
    rows = [pd(ctx, "TW", d) for d in days]
    assert rows[0]["equity_open_x100"] == 100_000_000
    for a, b in zip(rows, rows[1:]):
        assert b["equity_open_x100"] == a["equity_close_x100"]
    # hand calculation day 1: budget 500,000 -> 5 lots @99.5, target ceil_to_tick(99.5*1.02)=101.5
    # 1101 TP: gross (101.5-99.5)*5000 = 10000; conservative = 497,500*0.4% = 1990 -> +8010
    # 1201 close 98: gross -7500; conservative 1990 -> -9490
    assert rows[0]["net_pnl_x100"] == (8010 - 9490) * 100
    assert rows[0]["equity_close_x100"] == 100_000_000 - 148_000
    f = ctx.conn.execute("SELECT * FROM sim_fill WHERE order_id='TW:2026-12-02:1101'").fetchone()
    assert f["fill_status"] == "TAKE_PROFIT" and f["quantity_shares"] == 5000
    assert f["cost_conservative_x100"] == 199_000 and f["cost_rule_x100"] < 199_000
    assert f["net_pnl_rule_x100"] > f["net_pnl_x100"]  # A23
    st = ctx.conn.execute("SELECT * FROM strategy_stats_daily WHERE trade_date=?", (days[-1],)).fetchone()
    assert st["days_elapsed"] == 3 and st["orders_no_fill"] == 1
    assert D(st["total_net_return_pct"]) == (D(rows[2]["equity_close_x100"]) / D(100_000_000) - 1).quantize(D("0.000001"))


def test_A07_limit_down_lock_counted(tmp_path):
    ctx, clock = make_ctx(tmp_path)
    d = "2026-12-02"
    set_tw_day(ctx.data, d, ["1101", "1201"], {"1101": "close", "1201": "tp"}, close="90")
    run_day(ctx, clock, "TW", d)
    f = ctx.conn.execute("SELECT flags FROM sim_fill WHERE order_id='TW:2026-12-02:1101'").fetchone()[0]
    assert "LIMIT_DOWN_LOCK" in json.loads(f)
    assert ctx.conn.execute("SELECT limit_down_lock_count FROM strategy_stats_daily").fetchone()[0] == 1


def test_A11_halt_pending_review_blocks_next_day_until_reviewed(tmp_path):
    """A11: halt -> PENDING_REVIEW, critical alert, next day no_trade until manual review."""
    ctx, clock = make_ctx(tmp_path)
    d1, d2 = "2026-12-01", "2026-12-02"
    ctx.data.us[d1] = [us_symbol("AAA", d1)]
    ctx.data.bars[("US", "AAA", d1, "1m")] = session_bars("US", d1, "101.5")
    ctx.data.official[("US", "AAA", d1)] = DailyBar(d1, D("101.5"), D("102"), D("101"), None, halted=True)
    run_day(ctx, clock, "US", d1)
    assert pd(ctx, "US", d1)["status"] == "pending_review"
    a = ctx.conn.execute("SELECT severity FROM alert WHERE code='HALT_ANOMALY'").fetchone()
    assert a[0] == "critical"
    ctx.data.us[d2] = [us_symbol("AAA", d2)]
    run_day(ctx, clock, "US", d2, jobs=("prepare", "lock"))
    assert pd(ctx, "US", d2)["status"] == "no_trade" and pd(ctx, "US", d2)["no_trade_reason"] == "PREV_UNSETTLED"
    jobs.review_pending(ctx.conn, "US:2026-12-01:AAA", "100.00", "美股情報員", "停牌前最後成交價",
                        datetime(2026, 12, 2, 20, tzinfo=cal.TAIPEI))
    r1 = pd(ctx, "US", d1)
    assert r1["status"] == "settled" and r1["net_pnl_x100"] < 0
    assert pd(ctx, "US", d2)["equity_open_x100"] == r1["equity_close_x100"]
    assert ctx.conn.execute("SELECT COUNT(*) FROM audit_log WHERE action='manual_review'").fetchone()[0] == 1


def test_B01_reconcile_three_times_single_result_single_push(tmp_path):
    """B1: reconcile 3x -> one ledger result, one push."""
    ctx, clock = make_ctx(tmp_path)
    d = "2026-12-02"
    set_tw_day(ctx.data, d, ["1101", "1201"])
    run_day(ctx, clock, "TW", d, jobs=("prepare", "lock", "notify_pre"))
    for _ in range(3):
        jobs.job_reconcile(ctx, "TW", d)
        jobs.run_job(ctx, "TW", d, "reconcile")
        jobs.run_job(ctx, "TW", d, "notify_post")
    assert ctx.conn.execute("SELECT COUNT(*) FROM sim_fill").fetchone()[0] == 2
    assert ctx.conn.execute("SELECT MAX(revision) FROM pool_daily").fetchone()[0] == 1
    posts = [m for m, s in ctx.notifier.sent if m.kind == "post_market"]
    assert len(posts) == 1


def test_B02_lock_twice_does_not_change_orders(tmp_path):
    """B2: second lock run leaves locked orders untouched and is recorded as skipped/done."""
    ctx, clock = make_ctx(tmp_path)
    d = "2026-12-02"
    set_tw_day(ctx.data, d, ["1101", "1201"])
    run_day(ctx, clock, "TW", d, jobs=("prepare", "lock"))
    before = [dict(r) for r in ctx.conn.execute("SELECT * FROM daily_order ORDER BY order_id")]
    set_tw_day(ctx.data, d, ["1101", "1201"], close="120")
    assert jobs.run_job(ctx, "TW", d, "lock") == "done"
    assert jobs.job_lock(ctx, "TW", d) == "skipped"
    after = [dict(r) for r in ctx.conn.execute("SELECT * FROM daily_order ORDER BY order_id")]
    assert before == after


def test_B03_revised_raw_data_recompute_following_days(tmp_path):
    """B3: changed raw bars for a past day -> new revision + DATA_REVISED + audit_log; later days recomputed."""
    ctx, clock = make_ctx(tmp_path)
    d1, d2 = "2026-12-02", "2026-12-03"
    set_tw_day(ctx.data, d1, ["1101", "1201"])
    set_tw_day(ctx.data, d2, ["1101", "1201"])
    run_day(ctx, clock, "TW", d1)
    run_day(ctx, clock, "TW", d2)
    qty_before = [r[0] for r in ctx.conn.execute("SELECT quantity_shares FROM daily_order ORDER BY order_id")]
    old_close1 = pd(ctx, "TW", d1)["equity_close_x100"]
    # vendor revises day-1 bars of 1101: the take-profit bar never happened
    ctx.data.bars[("TW", "1101", d1, "1m")] = session_bars("TW", d1, "100", {10: ("100", "100", "99", "99.6")})
    clock["t"] = cal.local_dt("TW", d2, "18:00")
    jobs.job_reconcile(ctx, "TW", d1)
    f = ctx.conn.execute("SELECT * FROM sim_fill WHERE order_id='TW:2026-12-02:1101' AND is_current=1").fetchone()
    assert f["revision"] == 2 and "DATA_REVISED" in json.loads(f["flags"]) and f["fill_status"] == "CLOSE_OUT"
    assert ctx.conn.execute("SELECT COUNT(*) FROM sim_fill WHERE order_id='TW:2026-12-02:1101'").fetchone()[0] == 2
    assert ctx.conn.execute("SELECT COUNT(*) FROM audit_log WHERE entity='sim_fill'").fetchone()[0] == 1
    r1, r2 = pd(ctx, "TW", d1), pd(ctx, "TW", d2)
    assert r1["equity_close_x100"] < old_close1 and r1["revision"] == 2
    assert r2["equity_open_x100"] == r1["equity_close_x100"] and r2["revision"] == 2
    qty_after = [r[0] for r in ctx.conn.execute("SELECT quantity_shares FROM daily_order ORDER BY order_id")]
    assert qty_before == qty_after


def test_B04_crash_mid_reconcile_leaves_no_partial_data(tmp_path, monkeypatch):
    """B4: exception during settlement -> whole day's writes rolled back."""
    ctx, clock = make_ctx(tmp_path)
    d = "2026-12-02"
    set_tw_day(ctx.data, d, ["1101", "1201"])
    run_day(ctx, clock, "TW", d, jobs=("prepare", "lock"))

    def boom(*a, **k):
        raise RuntimeError("simulated crash")
    original = ledger.update_stats
    monkeypatch.setattr(ledger, "update_stats", boom)
    clock["t"] = cal.local_dt("TW", d, "14:30")
    assert jobs.run_job(ctx, "TW", d, "reconcile") == "failed"
    assert ctx.conn.execute("SELECT COUNT(*) FROM sim_fill").fetchone()[0] == 0
    assert ctx.conn.execute("SELECT COUNT(*) FROM raw_bar_snapshot").fetchone()[0] == 0
    assert pd(ctx, "TW", d)["status"] == "locked"
    monkeypatch.setattr(ledger, "update_stats", original)  # not undo(): keep autouse isolation
    clock["t"] = cal.local_dt("TW", d, "15:00")
    assert jobs.run_job(ctx, "TW", d, "reconcile") == "succeeded"
    assert pd(ctx, "TW", d)["status"] == "settled"


def test_B05_concurrent_trigger_only_one_gets_lease(tmp_path):
    """B5: two triggers of the same job -> only one acquires the lease."""
    ctx, clock = make_ctx(tmp_path)
    now = datetime(2026, 12, 2, 14, 30, tzinfo=cal.TAIPEI)
    conn2 = store.connect(tmp_path / "t.sqlite3")
    assert store.acquire_job(ctx.conn, "TW", "2026-12-02", "reconcile", now) == "acquired"
    assert store.acquire_job(conn2, "TW", "2026-12-02", "reconcile", now) == "busy"
    clock["t"] = now
    assert jobs.run_job(ctx, "TW", "2026-12-02", "reconcile") == "busy"


def test_A20_half_day_holiday_and_cancel_after_lock(tmp_path):
    """A20: half day / holiday -> no orders; holiday declared after lock -> all NO_FILL + flag."""
    ctx, clock = make_ctx(tmp_path)
    ctx2, clock2 = make_ctx(tmp_path / "b", start="2026-11-27")
    ctx2.data.us["2026-11-27"] = [us_symbol("AAA", "2026-11-27")]
    run_day(ctx2, clock2, "US", "2026-11-27", jobs=("prepare", "lock"))
    assert pd(ctx2, "US", "2026-11-27")["no_trade_reason"] == "HALF_DAY"
    assert ctx2.conn.execute("SELECT COUNT(*) FROM daily_order").fetchone()[0] == 0
    assert jobs.job_lock(ctx2, "TW", "2026-12-05") == "skipped"   # Saturday
    d = "2026-12-02"
    set_tw_day(ctx.data, d, ["1101", "1201"])
    run_day(ctx, clock, "TW", d, jobs=("prepare", "lock"))
    cal.set_override("TW", d, False)   # typhoon day declared after lock
    clock["t"] = cal.local_dt("TW", d, "14:30")
    jobs.job_reconcile(ctx, "TW", d)
    fills = ctx.conn.execute("SELECT fill_status, flags FROM sim_fill").fetchall()
    assert all(f[0] == "NO_FILL" and "HOLIDAY_CANCELLED" in f[1] for f in fills)
    assert {r[0] for r in ctx.conn.execute("SELECT order_status FROM daily_order")} == {"cancelled_holiday"}


def test_A13_skipped_zero_qty_in_jobs(tmp_path):
    ctx, clock = make_ctx(tmp_path)
    d = "2026-12-02"
    set_tw_day(ctx.data, d, ["1101", "1201"])
    from conftest import tw_history
    ctx.data.tw[d].history["1201"] = tw_history(close="2000", trade_date=d)  # 1 lot = 2,000,000 > budget
    ctx.data.tw[d].history["1201"] = [b for b in ctx.data.tw[d].history["1201"]]
    import daytrade.config as cfg
    store_params = json.loads(ctx.conn.execute("SELECT params_json FROM strategy_config WHERE market='TW'").fetchone()[0])
    store_params["tw"]["price_max"] = "3000"
    ctx.conn.execute("UPDATE strategy_config SET params_json=? WHERE market='TW'", (cfg.dumps(store_params),))
    ctx.data.tw[d].history["1201"] = tw_history(close="2000", rng="90", trade_date=d)
    run_day(ctx, clock, "TW", d)
    o = ctx.conn.execute("SELECT order_status, budget_x100 FROM daily_order WHERE symbol='1201'").fetchone()
    assert o["order_status"] == "skipped_zero_qty" and o["budget_x100"] == 50_000_000
    o2 = ctx.conn.execute("SELECT budget_x100, quantity_lots FROM daily_order WHERE symbol='1101'").fetchone()
    assert o2["budget_x100"] == 50_000_000 and o2["quantity_lots"] == 5
    f = ctx.conn.execute("SELECT fill_status FROM sim_fill WHERE order_id='TW:2026-12-02:1201'").fetchone()[0]
    assert f == "SKIPPED_ZERO_QTY"


def test_no_lookahead_cutoffs(tmp_path):
    """Pre-market queries carry a cutoff no later than the lock time."""
    ctx, clock = make_ctx(tmp_path)
    set_tw_day(ctx.data, "2026-12-02", ["1101", "1201"])
    ctx.data.us["2026-12-01"] = []
    run_day(ctx, clock, "TW", "2026-12-02", jobs=("prepare", "lock"))
    run_day(ctx, clock, "US", "2026-12-01", jobs=("prepare", "lock"))
    for m, d, cutoff in ctx.data.cutoffs:
        limit = cal.local_dt(m, d, "08:30" if m == "TW" else "09:20")
        assert cutoff <= limit


def test_A25_runs_indefinitely_past_day_60_even_when_failing(tmp_path):
    """P6 cancelled / infinite run: after day 60 with fail+early warning, orders and settlement continue."""
    ctx, clock = make_ctx(tmp_path, start="2026-08-01")
    conn = ctx.conn
    now_s = "2026-12-01T00:00:00+08:00"
    eq = 100_000_000
    d = cal.next_trading_day("TW", "2026-08-01")
    dates = []
    while len(dates) < 65:
        dates.append(d.isoformat())
        d = cal.next_trading_day("TW", d)
    for i, td in enumerate(dates[:-1], start=1):
        net = -int(eq * D("0.005"))
        eo = eq
        eq += net
        conn.execute("INSERT INTO pool_daily (pool_id, trade_date, config_version, day_index, status, equity_open_x100,"
                     " net_pnl_x100, equity_close_x100, equity_close_rule_x100, daily_return_pct, peak_equity_x100,"
                     " filled_count, picks_count, created_at, updated_at) VALUES ('TW-MAIN',?,1,?,'settled',?,?,?,?,"
                     "'-0.005',100000000,2,2,?,?)", (td, i, eo, net, eq, eq, now_s, now_s))
    last = dates[-1]
    set_tw_day(ctx.data, last, ["1101", "1201"], {"1101": "close", "1201": "close"}, close="99")
    res = run_day(ctx, clock, "TW", last)
    assert res["lock"] == "succeeded" and res["reconcile"] == "succeeded"
    row = pd(ctx, "TW", last)
    assert row["day_index"] == 65 and row["status"] == "settled"
    assert ctx.conn.execute("SELECT COUNT(*) FROM daily_order WHERE trade_date=?", (last,)).fetchone()[0] == 2
    st = ctx.conn.execute("SELECT gate_status, gate_detail_json FROM strategy_stats_daily WHERE trade_date=?",
                          (last,)).fetchone()
    detail = json.loads(st["gate_detail_json"])
    assert st["gate_status"] == "fail" and detail["stops_system"] is False and detail["next_checkpoint"] == 80
    assert detail["pass_lines"]["P6"]["reference_only"] is True
    assert ctx.conn.execute("SELECT COUNT(*) FROM alert WHERE code='GATE_EARLY_WARNING'").fetchone()[0] >= 1
    post = ctx.conn.execute("SELECT payload_json FROM notification_outbox WHERE dedupe_key=?",
                            (f"TW:{last}:post_market",)).fetchone()[0]
    assert "下一個檢查節點：第 80 個交易日" in post and "結束" not in post
    # and the next day still trades
    nxt = cal.next_trading_day("TW", last).isoformat()
    set_tw_day(ctx.data, nxt, ["1101", "1201"])
    assert run_day(ctx, clock, "TW", nxt, jobs=("prepare", "lock"))["lock"] == "succeeded"
    assert pd(ctx, "TW", nxt)["status"] == "locked"


def test_dry_run_notify_does_not_consume_job(tmp_path):
    ctx, clock = make_ctx(tmp_path)
    d = "2026-12-02"
    set_tw_day(ctx.data, d, ["1101", "1201"])
    run_day(ctx, clock, "TW", d, jobs=("prepare", "lock"))
    ctx.dry_run = True
    assert jobs.run_job(ctx, "TW", d, "notify_pre") == "dry_run"
    assert ctx.notifier.sent == [] and ctx.previews
    ctx.dry_run = False
    assert jobs.run_job(ctx, "TW", d, "notify_pre") == "succeeded"
    assert len(ctx.notifier.sent) == 1


def test_data_missing_daily_critical_empty_day(tmp_path):
    ctx, clock = make_ctx(tmp_path)
    d = "2026-12-02"
    set_tw_day(ctx.data, d, ["1101", "1201"])
    ctx.data.tw[d].daytrade_set = None
    run_day(ctx, clock, "TW", d)
    assert pd(ctx, "TW", d)["no_trade_reason"] == "DATA_MISSING_DAILY"
    assert ctx.conn.execute("SELECT severity FROM alert WHERE code='DATA_MISSING_DAILY'").fetchone()[0] == "critical"


def test_missing_1m_degrades_and_streak_alert(tmp_path):
    ctx, clock = make_ctx(tmp_path)
    for d in ("2026-12-02", "2026-12-03"):
        set_tw_day(ctx.data, d, ["1101", "1201"])
        for s in ("1101", "1201"):
            ctx.data.bars.pop(("TW", s, d, "1m"))
        run_day(ctx, clock, "TW", d)
    flags = [json.loads(r[0]) for r in ctx.conn.execute("SELECT flags FROM sim_fill")]
    assert all("FALLBACK_DAILY" in f for f in flags)
    # streak is counted per symbol: both symbols missed 1m bars on both days -> one critical each
    rows = ctx.conn.execute("SELECT alert_id, severity FROM alert WHERE code='DATA_MISSING_1M_STREAK'"
                            " ORDER BY alert_id").fetchall()
    assert [r[0] for r in rows] == ["DATA_MISSING_1M_STREAK:TW:2026-12-03:1101",
                                    "DATA_MISSING_1M_STREAK:TW:2026-12-03:1201"]
    assert all(r[1] == "critical" for r in rows)
    assert ctx.conn.execute("SELECT COUNT(*) FROM alert WHERE code='DATA_MISSING_1M' AND alert_id LIKE '%:'"
                            ).fetchone()[0] == 0  # no market-level (empty key) alert any more
