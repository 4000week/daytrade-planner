"""Strategy statistics, gate evaluation (P1–P5; P6 reference only), fail lines F1–F3,
early warnings (plan 4.6) and data-gap ratio (spec 3.5 / 11.4).

The system runs indefinitely: checkpoints (day 20/40/60, then every 20 days) only
produce verdict records and alerts; no result ever stops the system.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal

from daytrade.money import D, round_half_up

GAP_FLAGS = {"FALLBACK_5M", "FALLBACK_DAILY", "CLOSE_MISMATCH"}


def _r(x: Decimal | None, p: int = 6) -> str | None:
    return None if x is None else str(round_half_up(x, p))


def checkpoints_params(params: dict) -> tuple[list[int], int]:
    cp = params.get("checkpoints") or {"first": [20, 40, 60], "repeat_every_after_last": 20}
    return [int(x) for x in cp["first"]], int(cp["repeat_every_after_last"])


def is_checkpoint(day_index: int, params: dict) -> bool:
    first, every = checkpoints_params(params)
    if day_index in first:
        return True
    last = first[-1]
    return day_index > last and (day_index - last) % every == 0


def next_checkpoint(day_index: int, params: dict) -> int:
    """Next checkpoint strictly after day_index (no end date)."""
    first, every = checkpoints_params(params)
    for c in first:
        if c > day_index:
            return c
    last = first[-1]
    k = (day_index - last) // every + 1
    return last + k * every


def compute_stats(days: list[dict], fills: list[dict], initial_x100: int) -> dict:
    """days: pool_daily rows (settled/no_trade) in date order up to as-of date.
    fills: current sim_fill rows joined with order info for those days (excluding none)."""
    filled = [f for f in fills if f["fill_status"] in ("TAKE_PROFIT", "CLOSE_OUT")]
    tp = sum(1 for f in filled if f["fill_status"] == "TAKE_PROFIT")
    co = len(filled) - tp
    nofill = [f for f in fills if f["fill_status"] == "NO_FILL"]
    s: dict = {
        "days_elapsed": len(days),
        "trades_filled": len(filled),
        "trades_take_profit": tp,
        "trades_close_out": co,
        "orders_no_fill": len(nofill),
    }
    s["hit_rate"] = (Decimal(tp) / len(filled)) if filled else None
    s["avg_net_return"] = (sum(D(f["net_return_pct"]) for f in filled) / len(filled)) if filled else None
    last_eq = days[-1]["equity_close_x100"] if days else initial_x100
    s["total_net_return"] = Decimal(last_eq) / Decimal(initial_x100) - 1
    pos = sum(f["net_pnl_x100"] for f in filled if f["net_pnl_x100"] > 0)
    neg = sum(-f["net_pnl_x100"] for f in filled if f["net_pnl_x100"] < 0)
    s["profit_factor"] = (Decimal(pos) / Decimal(neg)) if neg > 0 else None
    s["profit_factor_note"] = None if neg > 0 else ("NO_LOSS" if pos > 0 else "NO_TRADES")
    peak = initial_x100
    mdd = Decimal(0)
    for d in days:
        eq = d["equity_close_x100"]
        peak = max(peak, eq)
        dd = Decimal(peak - eq) / Decimal(peak) if peak else Decimal(0)
        mdd = max(mdd, dd)
    s["max_drawdown"] = mdd
    trading = [d for d in days if d["status"] == "settled"]
    rets = [D(d["daily_return_pct"]) for d in trading if d.get("daily_return_pct") is not None]
    s["worst_day"] = min(rets) if rets else None
    # P6 left tail (reference only)
    if rets:
        n = max(1, int(len(rets) * Decimal("0.05")))
        worst = sorted(rets)[:n]
        avg_loss = abs(sum(min(Decimal(0), r) for r in worst) / n)
        win_days = [D(d["daily_return_pct"]) for d in trading
                    if (d.get("filled_count") or 0) > 0 and (d.get("net_pnl_x100") or 0) > 0]
        s["left_tail_ratio"] = (avg_loss / (sum(win_days) / len(win_days))) if win_days else None
    else:
        s["left_tail_ratio"] = None

    def count(flag):
        return sum(1 for f in fills if flag in (f.get("flags") or []))
    s["limit_down_lock_count"] = count("LIMIT_DOWN_LOCK")
    s["halt_count"] = count("HALT_ANOMALY")
    s["fallback_daily_count"] = count("FALLBACK_DAILY")
    s["fallback_5m_count"] = count("FALLBACK_5M")
    s["close_mismatch_count"] = count("CLOSE_MISMATCH")
    locked = [f for f in fills if f["fill_status"] != "SKIPPED_ZERO_QTY"]
    gaps = [f for f in locked if GAP_FLAGS & set(f.get("flags") or [])]
    s["data_gap_ratio"] = (Decimal(len(gaps)) / len(locked)) if locked else None
    s["fallback_daily_ratio"] = (Decimal(s["fallback_daily_count"]) / len(locked)) if locked else None
    s["half_position_days"] = sum(1 for d in days if d.get("allocation_ratio") == "0.5"
                                  and d.get("picks_count") == 1)
    s["no_trade_days"] = sum(1 for d in days if d["status"] == "no_trade")
    cfs = [D(f["cf_open_to_close_pct"]) for f in nofill if f.get("cf_open_to_close_pct") is not None]
    s["nofill_cf_avg"] = (sum(cfs) / len(cfs)) if cfs else None
    oc = []
    for f in filled:
        if f.get("official_open") and f.get("official_close") and D(f["official_open"]) > 0:
            oc.append((D(f["official_close"]) - D(f["official_open"])) / D(f["official_open"]))
    s["filled_avg_open_close"] = (sum(oc) / len(oc)) if oc else None
    return s


def evaluate_gate(stats: dict, day_index: int, params: dict, days: list[dict], fills: list[dict],
                  as_of: str) -> tuple[str, dict, list[dict]]:
    """Returns (gate_status, gate_detail, early_warnings). Never stops anything."""
    g = params["gate"]

    def item(value, ok, threshold, **extra):
        d = {"value": _r(value) if isinstance(value, Decimal) else value, "ok": ok, "threshold": threshold}
        d.update(extra)
        return d

    tr, pf, mdd, worst = stats["total_net_return"], stats["profit_factor"], stats["max_drawdown"], stats["worst_day"]
    avg = stats["avg_net_return"]
    pf_effective = pf if pf is not None else (Decimal("Infinity") if stats["profit_factor_note"] == "NO_LOSS" else None)
    p = {
        "P1": item(tr, tr > D(g["p1_total_return_gt"]), "> 0"),
        "P2": item(avg, avg is not None and avg >= D(g["p2_avg_trade_return_gte"]), ">= 0.0015"),
        "P3": item(pf, pf_effective is not None and pf_effective >= D(g["p3_profit_factor_gte"]), ">= 1.3",
                   note=stats["profit_factor_note"]),
        "P4": item(mdd, mdd < D(g["p4_mdd_lt"]), "< 0.10"),
        "P5": item(worst, worst is None or worst >= D(g["p5_worst_day_gte"]), ">= -0.04"),
        "P6": item(stats["left_tail_ratio"],
                   None if stats["left_tail_ratio"] is None else stats["left_tail_ratio"] <= D(g["p6_left_tail_lte"]),
                   "<= 4", reference_only=True),
    }
    f = {
        "F1": item(tr, tr <= D(g["f1_total_return_lte"]), "<= 0"),
        "F2": item(pf, pf_effective is not None and pf_effective < D(g["f2_profit_factor_lt"]), "< 1.0"),
        "F3": item(mdd, mdd > D(g["f3_mdd_gt"]), "> 0.15"),
    }
    pass_all = all(p[k]["ok"] for k in ("P1", "P2", "P3", "P4", "P5"))
    any_fail = any(v["ok"] for v in f.values())
    early = early_warnings(stats, params, days, fills, as_of)
    if day_index >= int(g["pass_check_from_day"]):
        status = "pass" if pass_all else ("fail" if any_fail else "adjust")
    elif day_index >= int(g["fail_check_from_day"]):
        status = "fail" if any_fail else "collecting"
    else:
        status = "collecting"
    if early and status == "collecting":
        status = "early_warning"
    detail = {
        "pass_lines": p, "fail_lines": f, "pass_all_p1_p5": pass_all, "any_fail": any_fail,
        "early_warnings": early, "day_index": day_index,
        "is_checkpoint": is_checkpoint(day_index, params),
        "next_checkpoint": next_checkpoint(day_index, params),
        "run_mode": "indefinite", "stops_system": False,
        "p6_reference_only": True,
    }
    return status, detail, early


def early_warnings(stats: dict, params: dict, days: list[dict], fills: list[dict], as_of: str) -> list[dict]:
    g = params["gate"]
    out = []
    if stats["max_drawdown"] > D(g["early_mdd_gt"]):
        out.append({"code": "MDD_GT_15", "message": f"最大資金回落 {_pct(stats['max_drawdown'])} 超過 15%"})
    today = next((d for d in days if d["trade_date"] == as_of), None)
    if today and today["status"] == "settled" and today.get("daily_return_pct") is not None \
            and D(today["daily_return_pct"]) < D(g["early_worst_day_lt"]):
        out.append({"code": "DAY_LOSS_GT_4", "message": f"單日總資金虧損 {_pct(D(today['daily_return_pct']))}，超過 −4%"})
    streak = 0
    for d in reversed(days):
        if d["status"] == "settled" and (d.get("net_pnl_x100") or 0) < 0:
            streak += 1
        else:
            break
    if streak >= int(g["early_neg_streak_days"]):
        out.append({"code": "NEG_STREAK_5", "message": f"已連續 {streak} 個交易日淨損益為負"})
    iso_week = date.fromisoformat(as_of).isocalendar()[:2]
    wk = sum(1 for f in fills
             if date.fromisoformat(f["trade_date"]).isocalendar()[:2] == iso_week
             and ({"LIMIT_DOWN_LOCK", "HALT_ANOMALY"} & set(f.get("flags") or [])))
    if wk >= int(g["early_weekly_anomaly_count"]):
        out.append({"code": "WEEKLY_ANOMALY", "message": f"本週已發生 {wk} 次跌停鎖死或停牌異常"})
    return out


def _pct(x: Decimal) -> str:
    q = round_half_up(x * 100, 2)
    return f"{q}%" if q >= 0 else f"−{abs(q)}%"


def stats_row_values(stats: dict) -> dict:
    return {
        "days_elapsed": stats["days_elapsed"],
        "trades_filled": stats["trades_filled"],
        "trades_take_profit": stats["trades_take_profit"],
        "trades_close_out": stats["trades_close_out"],
        "orders_no_fill": stats["orders_no_fill"],
        "hit_rate_pct": _r(stats["hit_rate"]),
        "avg_net_return_pct": _r(stats["avg_net_return"]),
        "total_net_return_pct": _r(stats["total_net_return"]),
        "profit_factor": _r(stats["profit_factor"]),
        "max_drawdown_pct": _r(stats["max_drawdown"]),
        "worst_day_return_pct": _r(stats["worst_day"]),
        "left_tail_ratio": _r(stats["left_tail_ratio"]),
        "limit_down_lock_count": stats["limit_down_lock_count"],
        "halt_count": stats["halt_count"],
        "fallback_daily_count": stats["fallback_daily_count"],
        "fallback_5m_count": stats["fallback_5m_count"],
        "close_mismatch_count": stats["close_mismatch_count"],
        "data_gap_ratio": _r(stats["data_gap_ratio"]),
        "half_position_days": stats["half_position_days"],
        "no_trade_days": stats["no_trade_days"],
        "nofill_cf_avg_pct": _r(stats["nofill_cf_avg"]),
        "filled_avg_open_close_pct": _r(stats["filled_avg_open_close"]),
    }
