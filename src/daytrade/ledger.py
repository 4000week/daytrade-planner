"""Daily compounding ledger (spec 4.2–4.3): settle a day, revisions, recompute-from."""
from __future__ import annotations

import json
from datetime import datetime
from decimal import Decimal

from daytrade import stats as st
from daytrade.db.store import POOL_IDS, audit, get_pool, iso
from daytrade.money import round_half_up

SETTLED_STATES = ("settled", "no_trade")


def prev_day_row(conn, market: str, trade_date: str):
    return conn.execute("SELECT * FROM pool_daily WHERE pool_id=? AND trade_date<? ORDER BY trade_date DESC LIMIT 1",
                        (POOL_IDS[market], trade_date)).fetchone()


def equity_open_for(conn, market: str, trade_date: str) -> tuple[int, int, int, bool]:
    """Returns (equity_open_x100, equity_open_rule_x100, prev_peak_x100, prev_settled)."""
    pool = get_pool(conn, market)
    prev = prev_day_row(conn, market, trade_date)
    if prev is None:
        cap = pool["initial_capital_x100"]
        return cap, cap, cap, True
    if prev["status"] not in SETTLED_STATES:
        return prev["equity_open_x100"], prev["equity_open_x100"], prev["peak_equity_x100"] or prev["equity_open_x100"], False
    rule = prev["equity_close_rule_x100"] if prev["equity_close_rule_x100"] is not None else prev["equity_close_x100"]
    return prev["equity_close_x100"], rule, prev["peak_equity_x100"] or prev["equity_close_x100"], True


def next_day_index(conn, market: str, trade_date: str) -> int:
    existing = conn.execute("SELECT day_index FROM pool_daily WHERE pool_id=? AND trade_date=?",
                            (POOL_IDS[market], trade_date)).fetchone()
    if existing:
        return existing[0]
    n = conn.execute("SELECT COUNT(*) FROM pool_daily WHERE pool_id=? AND trade_date<?",
                     (POOL_IDS[market], trade_date)).fetchone()[0]
    return n + 1


def current_fills(conn, market: str, trade_date: str | None = None, upto: str | None = None) -> list[dict]:
    q = ("SELECT f.*, o.symbol, o.name, o.trade_date, o.market, o.order_status, o.pick_rank FROM sim_fill f"
         " JOIN daily_order o ON o.order_id=f.order_id WHERE f.is_current=1 AND o.market=?")
    args: list = [market]
    if trade_date:
        q += " AND o.trade_date=?"
        args.append(trade_date)
    if upto:
        q += " AND o.trade_date<=?"
        args.append(upto)
    q += " ORDER BY o.trade_date, o.pick_rank"
    out = []
    for r in conn.execute(q, args):
        d = dict(r)
        d["flags"] = json.loads(d["flags"] or "[]")
        out.append(d)
    return out


def settle_day(conn, market: str, trade_date: str, now: datetime, actor: str = "system",
               reason: str = "settle") -> dict:
    """Compute pool_daily for a locked day from current fills. Caller holds the transaction."""
    pid = POOL_IDS[market]
    row = conn.execute("SELECT * FROM pool_daily WHERE pool_id=? AND trade_date=?", (pid, trade_date)).fetchone()
    if row is None:
        raise RuntimeError(f"pool_daily missing for {market} {trade_date}")
    eo, eo_rule, prev_peak, _ = equity_open_for(conn, market, trade_date)
    fills = current_fills(conn, market, trade_date)
    now_s = iso(now)
    before = dict(row)
    if row["status"] == "no_trade":
        vals = dict(equity_open_x100=eo, gross_pnl_x100=0, cost_conservative_x100=0, cost_rule_x100=0,
                    net_pnl_x100=0, net_pnl_rule_x100=0, equity_close_x100=eo, equity_close_rule_x100=eo_rule,
                    daily_return_pct="0.000000", filled_count=0)
        status = "no_trade"
    elif any(f["fill_status"] == "PENDING_REVIEW" for f in fills):
        vals = dict(equity_open_x100=eo, equity_close_x100=None, net_pnl_x100=None, equity_close_rule_x100=None)
        status = "pending_review"
    else:
        filled = [f for f in fills if f["fill_status"] in ("TAKE_PROFIT", "CLOSE_OUT")]
        g = sum(f["gross_pnl_x100"] or 0 for f in filled)
        cc = sum(f["cost_conservative_x100"] or 0 for f in filled)
        cr = sum(f["cost_rule_x100"] or 0 for f in filled)
        net = sum(f["net_pnl_x100"] or 0 for f in filled)
        net_rule = sum(f["net_pnl_rule_x100"] or 0 for f in filled)
        vals = dict(equity_open_x100=eo, gross_pnl_x100=g, cost_conservative_x100=cc, cost_rule_x100=cr,
                    net_pnl_x100=net, net_pnl_rule_x100=net_rule, equity_close_x100=eo + net,
                    equity_close_rule_x100=eo_rule + net_rule,
                    daily_return_pct=str(round_half_up(Decimal(net) / Decimal(eo), 6)) if eo else "0",
                    filled_count=len(filled))
        status = "settled"
    if vals.get("equity_close_x100") is not None:
        peak = max(prev_peak, vals["equity_close_x100"])
        vals["peak_equity_x100"] = peak
        vals["drawdown_pct"] = str(round_half_up(Decimal(peak - vals["equity_close_x100"]) / Decimal(peak), 6))
    vals["status"] = status
    changed = any(before.get(k) != v for k, v in vals.items())
    if not changed:
        return before
    revision = before["revision"]
    if before["status"] in SETTLED_STATES and before.get("equity_close_x100") is not None:
        revision += 1
        audit(conn, "pool_daily", f"{pid}:{trade_date}", "recompute",
              {k: before.get(k) for k in vals}, vals, actor, reason, now)
    sets = ", ".join(f"{k}=?" for k in vals)
    conn.execute(f"UPDATE pool_daily SET {sets}, revision=?, settled_at=?, updated_at=? WHERE pool_id=? AND trade_date=?",
                 (*vals.values(), revision, now_s if status in SETTLED_STATES else None, now_s, pid, trade_date))
    return dict(conn.execute("SELECT * FROM pool_daily WHERE pool_id=? AND trade_date=?", (pid, trade_date)).fetchone())


def update_stats(conn, market: str, trade_date: str, params: dict, config_version: int, now: datetime) -> dict:
    """Write strategy_stats_daily for trade_date. Returns {'row','status','detail','early'}."""
    pid = POOL_IDS[market]
    pool = get_pool(conn, market)
    days = [dict(r) for r in conn.execute(
        "SELECT * FROM pool_daily WHERE pool_id=? AND trade_date<=? AND status IN ('settled','no_trade')"
        " ORDER BY trade_date", (pid, trade_date))]
    fills = current_fills(conn, market, upto=trade_date)
    today = conn.execute("SELECT day_index FROM pool_daily WHERE pool_id=? AND trade_date=?", (pid, trade_date)).fetchone()
    day_index = today[0] if today else len(days)
    s = st.compute_stats(days, fills, pool["initial_capital_x100"])
    status, detail, early = st.evaluate_gate(s, day_index, params, days, fills, trade_date)
    vals = st.stats_row_values(s)
    vals["days_elapsed"] = day_index
    now_s = iso(now)
    existing = conn.execute("SELECT * FROM strategy_stats_daily WHERE pool_id=? AND trade_date=?",
                            (pid, trade_date)).fetchone()
    detail_json = json.dumps(detail, ensure_ascii=False, sort_keys=True)
    if existing is None:
        cols = ["pool_id", "trade_date", "config_version", *vals.keys(), "gate_status", "gate_detail_json",
                "revision", "created_at", "updated_at"]
        conn.execute(f"INSERT INTO strategy_stats_daily ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                     (pid, trade_date, config_version, *vals.values(), status, detail_json, 1, now_s, now_s))
    else:
        old = dict(existing)
        if any(old.get(k) != v for k, v in vals.items()) or old["gate_status"] != status \
                or old["gate_detail_json"] != detail_json:
            sets = ", ".join(f"{k}=?" for k in vals)
            conn.execute(f"UPDATE strategy_stats_daily SET {sets}, gate_status=?, gate_detail_json=?,"
                         " revision=revision+1, updated_at=? WHERE pool_id=? AND trade_date=?",
                         (*vals.values(), status, detail_json, now_s, pid, trade_date))
    return {"row": vals, "status": status, "detail": detail, "early": early, "stats": s}


def recompute_from(conn, market: str, from_date: str, params_for, now: datetime, actor: str = "system",
                   reason: str = "recompute") -> list[str]:
    """Re-settle every day >= from_date in order (quantities unchanged). params_for(date)->(ver, params)."""
    pid = POOL_IDS[market]
    dates = [r[0] for r in conn.execute("SELECT trade_date FROM pool_daily WHERE pool_id=? AND trade_date>=?"
                                        " ORDER BY trade_date", (pid, from_date))]
    done = []
    for d in dates:
        row = conn.execute("SELECT status FROM pool_daily WHERE pool_id=? AND trade_date=?", (pid, d)).fetchone()
        if row["status"] in ("planned", "locked"):
            # not yet reconciled: only refresh equity_open
            eo, _, _, _ = equity_open_for(conn, market, d)
            conn.execute("UPDATE pool_daily SET equity_open_x100=?, updated_at=? WHERE pool_id=? AND trade_date=?",
                         (eo, iso(now), pid, d))
            continue
        settle_day(conn, market, d, now, actor, reason)
        ver, params = params_for(d)
        update_stats(conn, market, d, params, ver, now)
        done.append(d)
    return done
