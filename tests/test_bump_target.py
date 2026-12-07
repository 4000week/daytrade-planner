"""Legacy strategy_config (1.01) is upgraded by bump-target, not by init_db."""
from datetime import datetime
from decimal import Decimal as D

from conftest import session_bars
from fakes import make_ctx, run_day, set_tw_day, us_symbol

from daytrade import calendar as cal
from daytrade import cli
from daytrade import config as cfg
from daytrade.db import store
from daytrade.types import DailyBar

NOW = datetime(2026, 12, 2, 15, 0, tzinfo=cal.TAIPEI)  # both markets' today = 2026-12-02
# next trading day TW = US = 2026-12-03
LEGACY = {
    "TW": {"tw": {"target_multiplier": "1.01", "buy_discount": "0.006"}},
    "US": {"us": {"target_multiplier": "1.01", "buy_multiplier": "0.997"}},
}


def _legacy_conn(tmp_path, start="2026-12-01"):
    conn = store.connect(tmp_path / "legacy.sqlite3")
    store.init_db(conn, start_trade_date=start, now=datetime(2026, 12, 1, 7, tzinfo=cal.TAIPEI),
                  params_override=LEGACY)
    return conn


def _mul(params, market):
    return params[market.lower()]["target_multiplier"]


def _tw_high(fd, d, symbols, high="101.0", close="100.2"):
    set_tw_day(fd, d, symbols, fills={s: "close" for s in symbols}, close=close)
    for s in symbols:
        ov = {10: ("100", "100", "99", "99.6"), 20: ("100.4", high, "100.4", "100.8")}
        fd.bars[("TW", s, d, "1m")] = session_bars("TW", d, "100", ov)
        fd.official[("TW", s, d)] = DailyBar(d, D("100"), D(high), D("99"), D(close), 1, D(1))


def test_legacy_init_keeps_101_until_bump_then_dates_split(tmp_path):
    conn = _legacy_conn(tmp_path)
    v1, p1 = store.active_config(conn, "TW", "2026-12-02")
    v2, p2 = store.active_config(conn, "US", "2026-12-02")
    assert _mul(p1, "TW") == "1.01" and _mul(p2, "US") == "1.01"
    assert p1["tw"]["buy_discount"] == "0.006"
    assert p2["us"]["buy_multiplier"] == "0.997"

    snapshot = [dict(r) for r in conn.execute("SELECT * FROM strategy_config ORDER BY config_version")]
    preview = store.bump_target_multiplier(conn, "1.02", NOW, dry_run=True)
    assert all(r["action"] == "insert" and r["written"] is False for r in preview)
    assert {r["market"]: r["effective_from"] for r in preview} == {"TW": "2026-12-03", "US": "2026-12-03"}
    after_dry = [dict(r) for r in conn.execute("SELECT * FROM strategy_config ORDER BY config_version")]
    assert after_dry == snapshot
    assert conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0] == 0

    applied = store.bump_target_multiplier(conn, "1.02", NOW, dry_run=False, backup_path=tmp_path / "legacy.sqlite3")
    assert all(r["action"] == "insert" and r["written"] is True for r in applied)
    tw_new = next(r for r in applied if r["market"] == "TW")
    us_new = next(r for r in applied if r["market"] == "US")
    assert tw_new["effective_from"] == us_new["effective_from"] == "2026-12-03"
    assert tw_new["previous_effective_to"] == "2026-12-02"

    for d in ("2026-12-01", "2026-12-02"):
        tv, tp = store.active_config(conn, "TW", d)
        uv, up = store.active_config(conn, "US", d)
        assert _mul(tp, "TW") == "1.01" and tv == 1
        assert _mul(up, "US") == "1.01" and uv == 2
    for d in ("2026-12-03", "2026-12-04"):
        tv, tp = store.active_config(conn, "TW", d)
        uv, up = store.active_config(conn, "US", d)
        assert _mul(tp, "TW") == "1.02" and tv == tw_new["config_version"]
        assert _mul(up, "US") == "1.02" and uv == us_new["config_version"]
        # other params copied from the legacy active version, not from code defaults
        assert tp["tw"]["buy_discount"] == "0.006"
        assert up["us"]["buy_multiplier"] == "0.997"
        assert tp["tw"]["buy_mode"] == "A" and up["us"]["qty_buffer"] == "1.001"

    n = conn.execute("SELECT COUNT(*) FROM strategy_config").fetchone()[0]
    again = store.bump_target_multiplier(conn, "1.02", NOW, dry_run=False)
    assert all(r["action"] == "unchanged" and r["written"] is False for r in again)
    assert conn.execute("SELECT COUNT(*) FROM strategy_config").fetchone()[0] == n
    later = store.bump_target_multiplier(
        conn, "1.02", datetime(2026, 12, 3, 15, tzinfo=cal.TAIPEI), dry_run=False)
    assert all(r["action"] == "unchanged" for r in later)
    assert conn.execute("SELECT COUNT(*) FROM strategy_config").fetchone()[0] == n


def test_upgraded_db_lock_reconcile_high_101_is_close_out_and_text_is_2pct(tmp_path):
    """After bump, a day on/after effective_from with ref 100 / high 101.0 is CLOSE_OUT, and the
    pre-market text says +2%. A day before effective_from still take-profits at +1% and is not rewritten."""
    ctx, clock = make_ctx(tmp_path, start="2026-12-01")
    # Simulate a d028d36-era DB: rewrite the seeded v1/v2 multipliers to 1.01 (init_db would
    # otherwise insert today's 1.02 defaults; ON CONFLICT would not update them either).
    for market in ("TW", "US"):
        ver, params = store.active_config(ctx.conn, market, "2026-12-01")
        params[market.lower()]["target_multiplier"] = "1.01"
        cfg.validate(params)
        ctx.conn.execute("UPDATE strategy_config SET params_json=? WHERE config_version=?",
                         (cfg.dumps(params), ver))
    v, p = store.active_config(ctx.conn, "TW", "2026-12-02")
    assert v == 1 and p["tw"]["target_multiplier"] == "1.01"

    d_old, d_new = "2026-12-02", "2026-12-03"
    _tw_high(ctx.data, d_old, ["1101", "1201"], high="101.0", close="100.2")
    _tw_high(ctx.data, d_new, ["1101", "1201"], high="101.0", close="100.2")

    store.bump_target_multiplier(ctx.conn, "1.02", NOW, dry_run=False, backup_path=tmp_path / "t.sqlite3")

    run_day(ctx, clock, "TW", d_old)
    fills_old = list(ctx.conn.execute(
        "SELECT order_id, fill_status, sell_price_exec, revision, is_current FROM sim_fill WHERE is_current=1"
        " AND order_id LIKE ?", (f"TW:{d_old}:%",)))
    assert fills_old and all(r["fill_status"] == "TAKE_PROFIT" and r["sell_price_exec"] == "100.5"
                             and r["revision"] == 1 for r in fills_old)
    pre_old = ctx.conn.execute(
        "SELECT payload_json FROM notification_outbox WHERE kind='pre_market' AND dedupe_key=?",
        (f"TW:{d_old}:pre_market",)).fetchone()[0]
    assert "規則：開盤前掛好買單與 +1% 賣單" in pre_old
    orders_old = [dict(r) for r in ctx.conn.execute("SELECT * FROM daily_order WHERE trade_date=?", (d_old,))]
    assert {o["target_sell_price"] for o in orders_old} == {"100.5"}
    assert {o["config_version"] for o in orders_old} == {1}

    run_day(ctx, clock, "TW", d_new)
    fills_new = list(ctx.conn.execute(
        "SELECT order_id, fill_status, sell_price_exec FROM sim_fill WHERE is_current=1 AND order_id LIKE ?",
        (f"TW:{d_new}:%",)))
    assert fills_new and all(r["fill_status"] == "CLOSE_OUT" and r["sell_price_exec"] == "100.2" for r in fills_new)
    orders_new = list(ctx.conn.execute("SELECT target_sell_price, config_version FROM daily_order WHERE trade_date=?",
                                       (d_new,)))
    assert {r["target_sell_price"] for r in orders_new} == {"101.5"}
    pre_new = ctx.conn.execute(
        "SELECT payload_json FROM notification_outbox WHERE kind='pre_market' AND dedupe_key=?",
        (f"TW:{d_new}:pre_market",)).fetchone()[0]
    assert "規則：開盤前掛好買單與 +2% 賣單" in pre_new
    assert "+1%" not in pre_new

    # history not rewritten
    fills_old_after = list(ctx.conn.execute(
        "SELECT fill_status, sell_price_exec, revision, is_current FROM sim_fill WHERE order_id LIKE ?",
        (f"TW:{d_old}:%",)))
    assert all(r["fill_status"] == "TAKE_PROFIT" and r["sell_price_exec"] == "100.5"
               and r["revision"] == 1 and r["is_current"] == 1 for r in fills_old_after)
    assert [dict(r) for r in ctx.conn.execute("SELECT * FROM daily_order WHERE trade_date=?", (d_old,))] == orders_old


def test_cli_dry_run_default_and_apply(tmp_path, capsys, monkeypatch):
    conn = _legacy_conn(tmp_path)
    conn.close()
    db = str(tmp_path / "legacy.sqlite3")
    monkeypatch.setattr(cli, "_now", lambda: NOW)

    assert cli.main(["--db", db, "bump-target", "--multiplier", "1.02"]) == 0
    out = capsys.readouterr().out
    assert "預覽（未寫入資料庫）" in out and "未加 --apply，沒有寫入" in out
    conn = store.connect(db)
    assert conn.execute("SELECT COUNT(*) FROM strategy_config").fetchone()[0] == 2
    assert store.active_config(conn, "TW", "2026-12-03")[1]["tw"]["target_multiplier"] == "1.01"
    conn.close()

    assert cli.main(["--db", db, "bump-target", "--multiplier", "1.02", "--apply"]) == 0
    out = capsys.readouterr().out
    assert "已寫入資料庫" in out
    conn = store.connect(db)
    assert conn.execute("SELECT COUNT(*) FROM strategy_config").fetchone()[0] == 4
    assert store.active_config(conn, "TW", "2026-12-02")[1]["tw"]["target_multiplier"] == "1.01"
    assert store.active_config(conn, "TW", "2026-12-03")[1]["tw"]["target_multiplier"] == "1.02"
    conn.close()

    assert cli.main(["--db", db, "bump-target", "--multiplier", "1.02", "--apply"]) == 0
    out = capsys.readouterr().out
    assert "不必新增" in out
    conn = store.connect(db)
    assert conn.execute("SELECT COUNT(*) FROM strategy_config").fetchone()[0] == 4
    conn.close()


def test_cli_dry_run_flag_wins_over_apply(tmp_path, capsys, monkeypatch):
    conn = _legacy_conn(tmp_path)
    conn.close()
    db = str(tmp_path / "legacy.sqlite3")
    monkeypatch.setattr(cli, "_now", lambda: NOW)
    assert cli.main(["--db", db, "bump-target", "--multiplier", "1.02", "--apply", "--dry-run"]) == 0
    assert "預覽（未寫入資料庫）" in capsys.readouterr().out
    conn = store.connect(db)
    assert conn.execute("SELECT COUNT(*) FROM strategy_config").fetchone()[0] == 2
    conn.close()
