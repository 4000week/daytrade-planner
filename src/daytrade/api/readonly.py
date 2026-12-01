"""Read-only query boundary for a future dashboard (spec chapter 12).
Pure query functions returning dicts; no HTTP server; never writes."""
from __future__ import annotations

import json

from daytrade.money import MARKET_CURRENCY, fmt_money


def _money(v, currency):
    return {"x100": v, "text": fmt_money(v, currency) if v is not None else None}


def list_pools(conn) -> list[dict]:
    out = []
    for p in conn.execute("SELECT * FROM pool ORDER BY pool_id"):
        last = conn.execute("SELECT equity_close_x100 FROM pool_daily WHERE pool_id=? AND equity_close_x100 IS NOT NULL"
                            " ORDER BY trade_date DESC LIMIT 1", (p["pool_id"],)).fetchone()
        cur = p["currency"]
        out.append({"pool_id": p["pool_id"], "market": p["market"], "currency": cur,
                    "initial_capital": _money(p["initial_capital_x100"], cur),
                    "equity": _money(last[0] if last else p["initial_capital_x100"], cur), "status": p["status"],
                    "display_name": p["display_name"]})
    return out


def equity_curve(conn, pool_id: str, start: str | None = None, end: str | None = None) -> list[dict]:
    cur = conn.execute("SELECT currency FROM pool WHERE pool_id=?", (pool_id,)).fetchone()[0]
    rows = conn.execute("SELECT * FROM v_equity_curve WHERE pool_id=? AND trade_date>=? AND trade_date<=?"
                        " ORDER BY trade_date", (pool_id, start or "0000", end or "9999"))
    return [{"trade_date": r["trade_date"], "day_index": r["day_index"],
             "equity_close": _money(r["equity_close_x100"], cur),
             "equity_close_rule": _money(r["equity_close_rule_x100"], cur),
             "daily_return_pct": r["daily_return_pct"], "drawdown_pct": r["drawdown_pct"], "status": r["status"]}
            for r in rows]


def day_detail(conn, pool_id: str, trade_date: str) -> dict:
    market = pool_id.split("-")[0]
    day = conn.execute("SELECT * FROM pool_daily WHERE pool_id=? AND trade_date=?", (pool_id, trade_date)).fetchone()
    cands = [dict(r) for r in conn.execute("SELECT * FROM candidate WHERE market=? AND trade_date=? AND"
                                           " (passed_hard=1 OR selected=1) ORDER BY rank", (market, trade_date))]
    orders = [dict(r) for r in conn.execute("SELECT * FROM daily_order WHERE pool_id=? AND trade_date=?"
                                            " ORDER BY pick_rank", (pool_id, trade_date))]
    fills = [dict(r) for r in conn.execute(
        "SELECT f.* FROM sim_fill f JOIN daily_order o ON o.order_id=f.order_id WHERE o.pool_id=? AND o.trade_date=?"
        " AND f.is_current=1", (pool_id, trade_date))]
    for f in fills:
        f["flags"] = json.loads(f["flags"] or "[]")
    return {"day": dict(day) if day else None, "candidates": cands, "orders": orders, "fills": fills}


def trades(conn, pool_id: str | None = None, start: str | None = None, end: str | None = None,
           status: str | None = None, cursor: str | None = None, limit: int = 100) -> dict:
    q = "SELECT * FROM v_trades WHERE trade_date>=? AND trade_date<=?"
    args: list = [start or "0000", end or "9999"]
    if pool_id:
        q += " AND pool_id=?"
        args.append(pool_id)
    if status:
        q += " AND fill_status=?"
        args.append(status)
    if cursor:
        q += " AND (trade_date || ':' || symbol) > ?"
        args.append(cursor)
    q += " ORDER BY trade_date, symbol LIMIT ?"
    args.append(limit + 1)
    rows = [dict(r) for r in conn.execute(q, args)]
    nxt = None
    if len(rows) > limit:
        rows = rows[:limit]
        nxt = f"{rows[-1]['trade_date']}:{rows[-1]['symbol']}"
    for r in rows:
        r["flags"] = json.loads(r["flags"] or "[]")
        r["net_pnl"] = _money(r["net_pnl_x100"], MARKET_CURRENCY[r["market"]])
    return {"items": rows, "next_cursor": nxt}


def stats(conn, pool_id: str, as_of: str | None = None) -> dict | None:
    r = conn.execute("SELECT * FROM strategy_stats_daily WHERE pool_id=? AND trade_date<=? ORDER BY trade_date DESC"
                     " LIMIT 1", (pool_id, as_of or "9999")).fetchone()
    if r is None:
        return None
    d = dict(r)
    d["gate_detail"] = json.loads(d.pop("gate_detail_json") or "null")
    return d


def alerts(conn, resolved: bool | None = None) -> list[dict]:
    q = "SELECT * FROM alert"
    if resolved is True:
        q += " WHERE resolved_at IS NOT NULL"
    elif resolved is False:
        q += " WHERE resolved_at IS NULL"
    return [dict(r) for r in conn.execute(q + " ORDER BY created_at")]


def config(conn, config_version: int) -> dict | None:
    r = conn.execute("SELECT * FROM strategy_config WHERE config_version=?", (config_version,)).fetchone()
    if r is None:
        return None
    d = dict(r)
    d["params"] = json.loads(d.pop("params_json"))
    return d
