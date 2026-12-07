"""Scheduled job bodies: prepare / lock / notify_pre / reconcile / notify_post / weekly.

Every job is idempotent with job_key '{market}:{trade_date}:{job_type}' and a lease
(spec 14.1). Network access happens outside DB transactions; each day's settlement
(sim_fill + pool_daily + strategy_stats_daily) is written in one transaction (B4).
"""
from __future__ import annotations

import json
import logging
import time as _time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Callable

from daytrade import alerts, calendar as cal, costs as cost_mod, ledger
from daytrade import reconciler as rc
from daytrade.allocation import allocate
from daytrade.db import store
from daytrade.db.store import POOL_IDS, iso, transaction
from daytrade.money import D, MARKET_CURRENCY, ratio_str, to_x100
from daytrade.providers.base import Deadline
from daytrade.notify import formatter, outbox
from daytrade.tw import orders as tw_orders
from daytrade.tw import screener as tw_screener
from daytrade.us import orders as us_orders
from daytrade.us import screener as us_screener

log = logging.getLogger("daytrade.jobs")

# Time budget for TW prepare data fetching (spec 5.1.1 / 9.2). Everything the job fetches from TWSE
# (requests, backoff sleeps, application-level retries) must end by min(start + budget, hard stop),
# so lock (08:30-08:40) and notify_pre still finish before the 09:00 open. The job lease must outlive
# the budget plus a margin for screening and DB writes, so a second run can never overlap.
DEFAULT_LEASE_SECONDS = 900
TW_PREPARE_MAX_BUDGET_SECONDS = 600
TW_PREPARE_HARD_STOP = "08:50"     # Asia/Taipei: 10 minutes left for lock + notify_pre before 09:00
LEASE_MARGIN_SECONDS = 300
assert TW_PREPARE_MAX_BUDGET_SECONDS + LEASE_MARGIN_SECONDS <= DEFAULT_LEASE_SECONDS


def tw_prepare_budget_seconds(trade_date: str, now: datetime) -> float:
    hard = cal.local_dt("TW", trade_date, TW_PREPARE_HARD_STOP)
    return max(0.0, min(float(TW_PREPARE_MAX_BUDGET_SECONDS), (hard - now).total_seconds()))

JOB_TYPES = ("prepare", "lock", "notify_pre", "reconcile", "notify_post", "weekly")
BAR_SOURCE_ZH = {"1m": "1 分 K", "5m": "5 分 K", "daily": "日線"}
ENGINE_SYMBOLS = {"TW": ["2330", "2317", "2454"], "US": ["AAPL", "MSFT", "NVDA"]}


@dataclass
class JobContext:
    conn: object
    data: object                       # market data service (see providers/service.py)
    notifier: object
    now: Callable[[], datetime] = lambda: datetime.now(cal.TAIPEI)
    dry_run: bool = False
    out: Callable[[str], None] = print
    db_path: str | None = None
    engine_check: bool = False
    backup: bool = True
    monotonic: Callable[[], float] = _time.monotonic   # clock for the fetch time budget (injectable)
    previews: list = field(default_factory=list)


# ---------------------------------------------------------------- runner

def run_job(ctx: JobContext, market: str, trade_date: str, job_type: str, lease_seconds: int = DEFAULT_LEASE_SECONDS,
            force: bool = False) -> str:
    """Returns 'succeeded' | 'skipped' | 'done' | 'busy' | 'failed'.
    force=True (reconcile only): re-run a job already finished, e.g. after a rule change;
    job_run keeps the same key with attempt + 1. Row-level idempotency still applies."""
    if force and job_type != "reconcile":
        raise ValueError("force re-run is only allowed for reconcile")
    if job_type not in JOB_TYPES:
        raise ValueError(job_type)
    started = _time.monotonic()
    now = ctx.now()
    if ctx.dry_run and job_type in ("notify_pre", "notify_post", "weekly"):
        # dry-run previews never touch job_run, so a later real run still sends
        fn = {"notify_pre": job_notify_pre, "notify_post": job_notify_post, "weekly": job_weekly}[job_type]
        fn(ctx, market, trade_date)
        return "dry_run"
    got = store.acquire_job(ctx.conn, market, trade_date, job_type, now, lease_seconds, force=force)
    if got in ("done", "busy"):
        _log(ctx, market, trade_date, job_type, got, started)
        return got
    try:
        fn = {"prepare": job_prepare, "lock": job_lock, "notify_pre": job_notify_pre,
              "reconcile": job_reconcile, "notify_post": job_notify_post, "weekly": job_weekly}[job_type]
        result = fn(ctx, market, trade_date) or "succeeded"
        store.finish_job(ctx.conn, market, trade_date, job_type, result, ctx.now())
        _log(ctx, market, trade_date, job_type, result, started)
        return result
    except Exception as exc:  # recorded, never crashes the caller
        log.exception("job failed")
        from daytrade import env
        err = env.redact(f"{type(exc).__name__}: {exc}")
        store.finish_job(ctx.conn, market, trade_date, job_type, "failed", ctx.now(), err)
        if job_type == "lock":
            with transaction(ctx.conn):
                alerts.raise_alert(ctx.conn, ctx.now(), market, trade_date, "critical", "LOCK_FAILED",
                                   f"{formatter.MARKET_ZH[market]}鎖定掛單失敗：{err}")
        _log(ctx, market, trade_date, job_type, "failed", started, err)
        return "failed"


def _log(ctx, market, trade_date, job_type, status, started, error=None):
    rec = {"job": f"daytrade-{market.lower()}-{job_type.replace('_', '-')}", "market": market,
           "trade_date": trade_date, "status": status, "elapsed_s": round(_time.monotonic() - started, 3)}
    if error:
        rec["error"] = error
    alerts.local_log("job", rec, ctx.now())


def _pool_started(conn, market: str, trade_date: str) -> bool:
    return trade_date >= store.get_pool(conn, market)["start_trade_date"]


def _upsert_pool_daily(conn, market, trade_date, config_version, status, now, **vals):
    pid = POOL_IDS[market]
    now_s = iso(now)
    row = conn.execute("SELECT * FROM pool_daily WHERE pool_id=? AND trade_date=?", (pid, trade_date)).fetchone()
    if row is None:
        day_index = ledger.next_day_index(conn, market, trade_date)
        eo = vals.pop("equity_open_x100")
        conn.execute("INSERT INTO pool_daily (pool_id, trade_date, config_version, day_index, status, equity_open_x100,"
                     " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
                     (pid, trade_date, config_version, day_index, status, eo, now_s, now_s))
    vals["status"] = status
    sets = ", ".join(f"{k}=?" for k in vals)
    conn.execute(f"UPDATE pool_daily SET {sets}, updated_at=? WHERE pool_id=? AND trade_date=?",
                 (*vals.values(), now_s, pid, trade_date))


# ---------------------------------------------------------------- prepare

def job_prepare(ctx: JobContext, market: str, trade_date: str) -> str:
    conn = ctx.conn
    if not _pool_started(conn, market, trade_date) or not cal.is_trading_day(market, trade_date):
        return "skipped"
    ver, params = store.active_config(conn, market, trade_date)
    now = ctx.now()
    if market == "US" and cal.is_half_day("US", trade_date) and not params["us"]["trade_half_days"]:
        return "skipped"
    eo, _, _, _ = ledger.equity_open_for(conn, market, trade_date)
    if market == "TW":
        cutoff = cal.local_dt("TW", trade_date, "08:30")
        result = _screen_tw(ctx, trade_date, cutoff, params)
    else:
        cutoff = min(now, cal.local_dt("US", trade_date, params["us"]["lock_time"]))
        result = _screen_us(ctx, trade_date, cutoff, params)
    with transaction(conn):
        _write_candidates(conn, market, trade_date, ver, result, now)
        existing = conn.execute("SELECT status FROM pool_daily WHERE pool_id=? AND trade_date=?",
                                (POOL_IDS[market], trade_date)).fetchone()
        if existing is None:
            _upsert_pool_daily(conn, market, trade_date, ver, "planned", now, equity_open_x100=eo)
        for a in result["alerts"]:
            alerts.raise_alert(conn, now, market, trade_date, a.severity, a.code, a.message, a.context)
    return "succeeded"


def _screen_tw(ctx, trade_date, cutoff, params) -> dict:
    if ctx.engine_check:
        return _engine_candidates(ctx, "TW", trade_date, cutoff)
    budget = tw_prepare_budget_seconds(trade_date, ctx.now())
    deadline = Deadline(budget, clock=ctx.monotonic)
    deadline.reason = (f"已到 {TW_PREPARE_HARD_STOP} 截止時間" if budget < TW_PREPARE_MAX_BUDGET_SECONDS
                       else f"{TW_PREPARE_MAX_BUDGET_SECONDS} 秒時間預算（最晚 {TW_PREPARE_HARD_STOP}）用完")
    inp = ctx.data.tw_screen_input(trade_date, cutoff, params, deadline=deadline)
    outp = tw_screener.screen(inp, params)
    return {"candidates": outp.candidates, "picks": outp.picks, "empty_reason": outp.empty_reason,
            "alerts": outp.alerts}


def _screen_us(ctx, trade_date, cutoff, params) -> dict:
    if ctx.engine_check:
        return _engine_candidates(ctx, "US", trade_date, cutoff)
    syms, data_alerts = ctx.data.us_screen_symbols(trade_date, cutoff, params)
    outp = us_screener.screen(syms, trade_date, params)
    return {"candidates": outp.candidates, "picks": outp.picks, "empty_reason": outp.empty_reason,
            "alerts": data_alerts + outp.alerts}


def _engine_candidates(ctx, market, trade_date, cutoff) -> dict:
    """Replay engine-check mode: fixed liquid symbols, prices per the normal rules."""
    from daytrade.types import Alert
    cands, picks, al = [], [], []
    for i, sym in enumerate(ENGINE_SYMBOLS[market], start=1):
        ref = ctx.data.engine_ref(market, sym, trade_date, cutoff)
        if ref is None:
            al.append(Alert("warning", "DATA_MISSING_DAILY", f"引擎檢查模式取不到 {sym} 的參考價"))
            continue
        feats = {"prev_close": str(ref["prev_close"]), "p_pre": str(ref["ref_price"]), "engine_check": True}
        row = {"symbol": sym, "name": ref.get("name", ""), "passed_hard": True, "reject_reasons": [],
               "features": feats, "score": None, "rank": i, "group_key": None, "selected": True,
               "pick_reason": "引擎檢查模式固定標的"}
        cands.append(row)
        picks.append(row)
    return {"candidates": cands, "picks": picks, "empty_reason": None if picks else "DATA_MISSING_DAILY",
            "alerts": al}


def _write_candidates(conn, market, trade_date, ver, result, now):
    now_s = iso(now)
    conn.execute("DELETE FROM candidate WHERE market=? AND trade_date=?", (market, trade_date))
    for c in result["candidates"]:
        feats = dict(c["features"])
        if c.get("pick_reason"):
            feats["pick_reason"] = c["pick_reason"]
        conn.execute(
            "INSERT INTO candidate (market, trade_date, symbol, name, config_version, passed_hard, reject_reasons,"
            " features_json, score, rank, group_key, selected, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (market, trade_date, c["symbol"], c.get("name"), ver, int(bool(c["passed_hard"])),
             json.dumps(c["reject_reasons"], ensure_ascii=False), json.dumps(feats, ensure_ascii=False, default=str),
             c.get("score"), c.get("rank"), c.get("group_key"), int(bool(c["selected"])), now_s, now_s))
    conn.execute("INSERT INTO app_setting (setting_key, setting_value, description, updated_by, created_at, updated_at)"
                 " VALUES (?,?,?,?,?,?) ON CONFLICT(setting_key) DO UPDATE SET setting_value=excluded.setting_value,"
                 " updated_at=excluded.updated_at",
                 (f"screen.{market}.{trade_date}.empty_reason", result["empty_reason"] or "", "盤前選股空手原因",
                  "system", now_s, now_s))


# ---------------------------------------------------------------- lock

def job_lock(ctx: JobContext, market: str, trade_date: str) -> str:
    conn = ctx.conn
    if not _pool_started(conn, market, trade_date) or not cal.is_trading_day(market, trade_date):
        return "skipped"
    ver, params = store.active_config(conn, market, trade_date)
    now = ctx.now()
    pid = POOL_IDS[market]
    currency = MARKET_CURRENCY[market]
    # B2: already locked -> never touch existing orders
    if conn.execute("SELECT 1 FROM daily_order WHERE market=? AND trade_date=? LIMIT 1", (market, trade_date)).fetchone():
        return "skipped"
    row = conn.execute("SELECT status FROM pool_daily WHERE pool_id=? AND trade_date=?", (pid, trade_date)).fetchone()
    if row is not None and row["status"] in ("locked", "settled", "no_trade", "pending_review"):
        return "skipped"
    eo, _, _, prev_ok = ledger.equity_open_for(conn, market, trade_date)

    def no_trade(reason: str, detail: str | None = None):
        with transaction(conn):
            _upsert_pool_daily(conn, market, trade_date, ver, "no_trade", now, equity_open_x100=eo,
                               no_trade_reason=reason, picks_count=0, reserved_cash_x100=eo,
                               allocation_ratio=None)
            ledger.settle_day(conn, market, trade_date, now)
            outbox.enqueue(conn, formatter.no_trade_message(market, trade_date, reason, detail, ver, eo, currency), now)
        return "succeeded"

    if market == "US" and cal.is_half_day("US", trade_date) and not params["us"]["trade_half_days"]:
        return no_trade("HALF_DAY")
    if not prev_ok:
        with transaction(conn):
            alerts.raise_alert(conn, now, market, trade_date, "critical", "PREV_UNSETTLED",
                               f"{formatter.MARKET_ZH[market]}前一交易日尚未結算（待人工覆核），本日空手。")
        return no_trade("PREV_UNSETTLED")
    if market == "US":
        # final screening at the 09:20 lock time (giveback check, 09:20 pre-market price)
        cutoff = cal.local_dt("US", trade_date, params["us"]["lock_time"])
        result = _screen_us(ctx, trade_date, cutoff, params)
        with transaction(conn):
            _write_candidates(conn, market, trade_date, ver, result, now)
            for a in result["alerts"]:
                alerts.raise_alert(conn, now, market, trade_date, a.severity, a.code, a.message, a.context)
    else:
        if conn.execute("SELECT 1 FROM candidate WHERE market=? AND trade_date=? LIMIT 1", (market, trade_date)).fetchone() is None:
            empty = store.get_setting(conn, f"screen.{market}.{trade_date}.empty_reason")
            if empty is None:
                with transaction(conn):
                    alerts.raise_alert(conn, now, market, trade_date, "critical", "LOCK_FAILED",
                                       "台股鎖定時點沒有盤前候選池（盤前工作未完成），本日空手。")
                return no_trade("LOCK_FAILED")
    empty = store.get_setting(conn, f"screen.{market}.{trade_date}.empty_reason") or None
    picks = [dict(r) for r in conn.execute(
        "SELECT * FROM candidate WHERE market=? AND trade_date=? AND selected=1 ORDER BY rank", (market, trade_date))]
    if empty or len(picks) < int(params["min_picks"]):
        return no_trade(empty or ("EMPTY_DAY_INSUFFICIENT_PICKS" if market == "TW" else "EMPTY_DAY_NO_CANDIDATE"))
    alloc = allocate(eo, len(picks), int(params["min_picks"]), params["max_position_ratio"], currency)
    now_s = iso(now)
    order_rows = []
    for p in picks:
        f = json.loads(p["features_json"])
        prev_close = D(f["prev_close"])
        if market == "TW":
            o = tw_orders.build_order(prev_close, alloc.budget_x100, params)
            qty, lots, ref = o.shares, o.lots, o.ref_price
            buy, tgt, up, down, capped, est = o.buy_price, o.target_price, o.limit_up, o.limit_down, o.target_capped, o.est_cost_x100
        else:
            o = us_orders.build_order(D(f["p_pre"]), alloc.budget_x100, params)
            qty, lots, ref = o.shares, None, o.ref_price
            buy, tgt, up, down, capped, est = o.buy_price, o.target_price, None, None, False, o.est_cost_x100
        order_rows.append({
            "order_id": f"{market}:{trade_date}:{p['symbol']}", "pool_id": pid, "market": market,
            "trade_date": trade_date, "symbol": p["symbol"], "name": p["name"], "config_version": ver,
            "pick_rank": p["rank"], "ref_price": str(ref), "prev_close": str(prev_close),
            "limit_up_price": None if up is None else str(up), "limit_down_price": None if down is None else str(down),
            "buy_limit_price": str(buy), "target_sell_price": str(tgt), "target_capped": int(capped),
            "quantity_shares": qty, "quantity_lots": lots, "budget_x100": alloc.budget_x100,
            "position_ratio": alloc.ratio_str, "est_cost_x100": est,
            "order_status": "locked" if qty > 0 else "skipped_zero_qty",
            "pick_reason": f.get("pick_reason"), "locked_at": now_s,
            "tags": json.dumps(["engine_check"] if ctx.engine_check else []), "created_at": now_s, "updated_at": now_s})
    idle = sum(r["budget_x100"] - r["est_cost_x100"] for r in order_rows)
    with transaction(conn):
        for r in order_rows:
            cols = list(r.keys())
            conn.execute(f"INSERT INTO daily_order ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})"
                         " ON CONFLICT(order_id) DO NOTHING", tuple(r.values()))
        _upsert_pool_daily(conn, market, trade_date, ver, "locked", now, equity_open_x100=eo,
                           picks_count=len(order_rows), allocation_ratio=alloc.ratio_str,
                           reserved_cash_x100=alloc.reserved_x100, idle_cash_x100=idle, no_trade_reason=None)
        notes = []
        if ctx.engine_check:
            notes.append("回放引擎檢查模式")
        mul = params["tw" if market == "TW" else "us"]["target_multiplier"]
        msg = formatter.pre_market_message(market, trade_date, ver, eo, currency, order_rows, alloc.reserved_x100,
                                           idle, alloc.ratio_str, engine_check=ctx.engine_check,
                                           target_multiplier=mul)
        outbox.enqueue(conn, msg, now)
    return "succeeded"


# ---------------------------------------------------------------- notify

def _dispatch_day(ctx, market, trade_date, kinds) -> str:
    keys = [r[0] for r in ctx.conn.execute(
        "SELECT dedupe_key FROM notification_outbox WHERE status='pending' AND (dedupe_key LIKE ? OR"
        " (kind='alert' AND market=?))", (f"{market}:{trade_date}:%", market))]
    keys = [k for k in keys if any(f":{kd}" in k for kd in kinds) or k.startswith("alert:")]
    res = outbox.dispatch(ctx.conn, ctx.notifier, ctx.now(), dry_run=ctx.dry_run, keys=keys,
                          out=ctx.out if ctx.dry_run else None)
    ctx.previews += [r for r in res if r.get("dry_run")]
    if ctx.dry_run:
        return "skipped"  # dry-run never marks the job as done
    return "succeeded" if all(r.get("ok") for r in res) else "failed"


def job_notify_pre(ctx: JobContext, market: str, trade_date: str) -> str:
    return _dispatch_day(ctx, market, trade_date, ("pre_market", "no_trade"))


def job_notify_post(ctx: JobContext, market: str, trade_date: str) -> str:
    return _dispatch_day(ctx, market, trade_date, ("post_market",))


# ---------------------------------------------------------------- reconcile

def _fetch_bars(ctx, market, symbol, trade_date, rules, close_official=None,
                volume_ref=None) -> tuple[dict, dict, list[str]]:
    """Returns ({'1m':bars,'5m':bars}, {interval: provider}, errors).

    5m bars are fetched as a spare whenever the 1m bars may be incomplete: no bars, fewer
    than min_bar_count, or (TW) the official-volume check already says incomplete. A
    fetched 5m set is not necessarily used (spec 7.4.3)."""
    bars, prov, errs = {}, {}, []
    try:
        p, b = ctx.data.intraday(market, symbol, trade_date, "1m")
        bars["1m"], prov["1m"] = b, p
    except Exception as exc:
        errs.append(f"1m: {exc}")
        bars["1m"] = []
    maybe_incomplete = len(bars["1m"]) == 0 or len(bars["1m"]) < rules.min_bars_1m
    if not maybe_incomplete:
        maybe_incomplete = rc.select_source({"1m": bars["1m"]}, rules, trade_date, prov, volume_ref,
                                            close_official)[0] != "1m"
    if maybe_incomplete:
        try:
            p, b = ctx.data.intraday(market, symbol, trade_date, "5m")
            bars["5m"], prov["5m"] = b, p
        except Exception as exc:
            errs.append(f"5m: {exc}")
    return bars, prov, errs


def _save_snapshot(conn, market, trade_date, symbol, provider, interval, payload, now) -> tuple[str, str]:
    h = store.content_hash(payload)
    sid = f"{market}:{trade_date}:{symbol}:{interval}:{h[:16]}"
    now_s = iso(now)
    conn.execute("INSERT INTO raw_bar_snapshot (snapshot_id, market, trade_date, symbol, provider, interval, bar_count,"
                 " content_hash, payload, fetched_at, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)"
                 " ON CONFLICT(snapshot_id) DO NOTHING",
                 (sid, market, trade_date, symbol, provider, interval, len(payload) if isinstance(payload, list) else 1,
                  h, json.dumps(payload, ensure_ascii=False), now_s, now_s, now_s))
    return sid, h


def _save_source_snapshot(conn, provider, dataset, as_of, payload, now) -> str:
    """Non-bar evidence (e.g. official volume reference) in raw_source_snapshot, so the
    completeness decision can be reproduced later."""
    h = store.content_hash(payload)
    now_s = iso(now)
    sid = f"{provider}:{dataset}:{as_of}:{h[:16]}"
    conn.execute("INSERT INTO raw_source_snapshot (snapshot_id, provider, dataset, as_of, content_hash, payload,"
                 " fetched_at, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(snapshot_id) DO NOTHING",
                 (sid, provider, dataset, as_of, h, json.dumps(payload, ensure_ascii=False), now_s, now_s, now_s))
    return sid


def job_reconcile(ctx: JobContext, market: str, trade_date: str) -> str:
    conn = ctx.conn
    pid = POOL_IDS[market]
    if not _pool_started(conn, market, trade_date):
        return "skipped"
    day = conn.execute("SELECT * FROM pool_daily WHERE pool_id=? AND trade_date=?", (pid, trade_date)).fetchone()
    ver, params = store.active_config(conn, market, trade_date)
    now = ctx.now()
    if day is None:
        if not cal.is_trading_day(market, trade_date):
            return "skipped"
        with transaction(conn):
            eo, _, _, _ = ledger.equity_open_for(conn, market, trade_date)
            _upsert_pool_daily(conn, market, trade_date, ver, "no_trade", now, equity_open_x100=eo,
                               no_trade_reason="LOCK_FAILED", reserved_cash_x100=eo)
            ledger.settle_day(conn, market, trade_date, now)
            ledger.update_stats(conn, market, trade_date, params, ver, now)
        return "succeeded"
    if day["status"] == "no_trade":
        with transaction(conn):
            ledger.settle_day(conn, market, trade_date, now)
            info = ledger.update_stats(conn, market, trade_date, params, ver, now)
            _gate_alerts(conn, market, trade_date, info, params, now)
        return "succeeded"
    orders = [dict(r) for r in conn.execute("SELECT * FROM daily_order WHERE market=? AND trade_date=? ORDER BY pick_rank",
                                            (market, trade_date))]
    rules = rc.MarketRules.from_params(params)
    holiday = not cal.is_trading_day(market, trade_date)
    # ---- fetch (outside the transaction)
    fetched = {}
    for o in orders:
        if o["order_status"] != "locked" or holiday:
            continue
        errs = []
        try:
            p_off, official = ctx.data.official_daily(market, o["symbol"], trade_date)
        except Exception as exc:
            p_off, official = None, None
            errs.append(f"official: {exc}")
        vref = None
        if market == "TW":
            try:  # never lets reconciliation fail (spec 7.4.3)
                vref = ctx.data.tw_volume_reference(o["symbol"], trade_date)
            except Exception as exc:
                errs.append(f"volume_ref: {exc}")
        bars, prov, bar_errs = _fetch_bars(ctx, market, o["symbol"], trade_date, rules,
                                           official.close if official is not None else None, vref)
        fetched[o["order_id"]] = (bars, prov, p_off, official, errs + bar_errs, vref)
    # ---- compute + write atomically
    with transaction(conn):
        day_alerts = []
        for o in orders:
            _reconcile_order(conn, ctx, market, trade_date, o, fetched.get(o["order_id"]), rules, params,
                             holiday, now, day_alerts)
        settled = ledger.settle_day(conn, market, trade_date, now)
        info = ledger.update_stats(conn, market, trade_date, params, ver, now)
        for sev, code, msg, ctxd, key in day_alerts:
            alerts.raise_alert(conn, now, market, trade_date, sev, code, msg, ctxd, key=key)
        _gate_alerts(conn, market, trade_date, info, params, now)
        if settled["status"] == "pending_review":
            pass  # HALT alert already raised; no post-market report until reviewed
        else:
            # later trading days that were already settled must be recomputed in order
            later = conn.execute("SELECT 1 FROM pool_daily WHERE pool_id=? AND trade_date>? AND status IN"
                                 " ('settled','no_trade') LIMIT 1", (pid, trade_date)).fetchone()
            if later:
                nxt = conn.execute("SELECT MIN(trade_date) FROM pool_daily WHERE pool_id=? AND trade_date>?",
                                   (pid, trade_date)).fetchone()[0]
                ledger.recompute_from(conn, market, nxt, lambda d: store.active_config(conn, market, d), now,
                                      reason="earlier day re-reconciled")
            _enqueue_post(conn, ctx, market, trade_date, settled, info, now)
    if ctx.backup and ctx.db_path and not ctx.dry_run:
        store.backup_db(conn, ctx.db_path, now=now)
    return "succeeded"


def _enqueue_post(conn, ctx, market, trade_date, settled, info, now):
    pool = store.get_pool(conn, market)
    fills = ledger.current_fills(conn, market, trade_date)
    msg = formatter.post_market_message(market, trade_date, MARKET_CURRENCY[market], settled, fills, info["row"],
                                        info["status"], info["detail"], pool["initial_capital_x100"],
                                        pool["start_trade_date"], engine_check=ctx.engine_check)
    rev = settled["revision"]
    if rev > 1:
        msg.dedupe_key = f"{msg.dedupe_key}:r{rev}"
        msg.title += f"（修訂第 {rev} 版）"
    outbox.enqueue(conn, msg, now)


def _reconcile_order(conn, ctx, market, trade_date, o, fetched, rules, params, holiday, now, day_alerts):
    oid = o["order_id"]
    cur = conn.execute("SELECT * FROM sim_fill WHERE order_id=? AND is_current=1", (oid,)).fetchone()
    if o["order_status"] == "skipped_zero_qty":
        if cur is None:
            _insert_fill(conn, oid, 1, {"fill_status": "SKIPPED_ZERO_QTY", "quantity_shares": 0, "flags": "[]"}, now)
        return
    spec = rc.OrderSpec(market, trade_date, D(o["buy_limit_price"]), D(o["target_sell_price"]), D(o["prev_close"]),
                        bool(o["target_capped"]), D(o["limit_down_price"]) if o["limit_down_price"] else None,
                        holiday_cancelled=holiday)
    snapshot_id, hashes = None, {}
    official, vref = None, None
    if holiday:
        res = rc.reconcile(spec, None, None, rules)
        conn.execute("UPDATE daily_order SET order_status='cancelled_holiday', updated_at=? WHERE order_id=?",
                     (iso(now), oid))
    else:
        bars, prov, p_off, official_bar, errs, vref = fetched
        if vref is not None:
            _save_source_snapshot(conn, "twse", f"tw_volume_reference:{o['symbol']}", trade_date, vref.to_json(), now)
        for iv in ("1m", "5m"):
            if bars.get(iv):
                sid, h = _save_snapshot(conn, market, trade_date, o["symbol"], prov.get(iv, "unknown"), iv,
                                        [b.to_json() for b in bars[iv]], now)
                hashes[iv] = h
                if iv == "1m" or snapshot_id is None:
                    snapshot_id = sid
        if official_bar is not None:
            sid, h = _save_snapshot(conn, market, trade_date, o["symbol"], p_off or "unknown", "1d",
                                    official_bar.to_json(), now)
            hashes["1d"] = h
            if snapshot_id is None:
                snapshot_id = sid
            official = rc.OfficialDaily(official_bar.open, official_bar.high, official_bar.low, official_bar.close,
                                        official_bar.halted)
        res = rc.reconcile(spec, bars, official, rules, providers=prov, volume_ref=vref)
        sym = o["symbol"]
        src_zh = BAR_SOURCE_ZH.get(res.bar_source, res.bar_source)
        actx = {"symbol": sym, "errors": errs, "completeness": res.notes.get("completeness"),
                "bars_1m": res.notes.get("bars_1m"), "bar_volume_lots": res.notes.get("bar_volume_lots"),
                "volume_ref": None if vref is None else vref.to_json()}
        for code, detail in res.warnings:
            if code == "DATA_MISSING_1M":
                # one alert per symbol, only when the 1m bars are really missing (spec 7.4.3)
                day_alerts.append(("warning", "DATA_MISSING_1M",
                                   f"{sym} 盤後 1 分 K 缺漏（{detail}），已降級為 {src_zh}", actx, sym))
                prev_d = cal.prev_trading_day(market, trade_date).isoformat()
                if conn.execute("SELECT 1 FROM alert WHERE alert_id=?",
                                (f"DATA_MISSING_1M:{market}:{prev_d}:{sym}",)).fetchone():
                    day_alerts.append(("critical", "DATA_MISSING_1M_STREAK",
                                       f"{formatter.MARKET_ZH[market]} {sym} 連續 2 個交易日 1 分 K 缺漏"
                                       f"（{prev_d}、{trade_date}），請檢查資料源",
                                       {"symbol": sym, "prev_trade_date": prev_d}, sym))
            elif code == "BAR_COUNT_LOW":
                day_alerts.append(("warning", "BAR_COUNT_LOW",
                                   f"{sym} 盤後 1 分 K 根數偏少（{detail}），已改用 {src_zh}", actx, sym))
            elif code == "CLOSE_MISMATCH":
                day_alerts.append(("warning", "CLOSE_MISMATCH", f"{sym} 分 K 收盤與官方收盤價差異超過門檻（{detail}）",
                                   {"symbol": sym}, sym))
        if res.fill_status == "PENDING_REVIEW":
            day_alerts.append(("critical", "HALT_ANOMALY",
                               f"{o['symbol']} 收盤時停牌或無官方收盤價，暫不入帳，請人工覆核；覆核前該市場暫停新掛單。",
                               {"order_id": oid}, o["symbol"]))
    vals = _fill_values(market, trade_date, o, res, official, params, day_alerts)
    vals["raw_snapshot_id"] = snapshot_id
    vals["_hashes"] = hashes
    if not holiday:
        vals["_notes"] = _completeness_note(res, vref)
    if cur is None:
        _insert_fill(conn, oid, 1, vals, now)
        return
    old_h = json.loads(cur["review_note"] or "{}").get("hashes") if (cur["review_note"] or "").startswith("{") else None
    comparable = ("fill_status", "buy_price_exec", "sell_price_exec", "net_pnl_x100", "flags", "bar_source",
                  "buy_time", "sell_time")
    same = all(str(cur[k]) == str(vals.get(k)) for k in comparable)
    if cur["reviewed_by"]:
        return  # manual review result is authoritative; never overwritten automatically
    # DATA_REVISED only when the same interval's raw data changed; a spare 5m set fetched
    # (or no longer fetched) under a different completeness rule is not a data revision
    revised = old_h is not None and any(k in hashes and old_h[k] != hashes[k] for k in old_h)
    if same and not revised:
        return  # B1: idempotent
    if revised:
        flags = json.loads(vals["flags"])
        if "DATA_REVISED" not in flags:
            flags.append("DATA_REVISED")
        vals["flags"] = json.dumps(flags)
    if same and json.loads(vals["flags"]) == json.loads(cur["flags"] or "[]"):
        return
    conn.execute("UPDATE sim_fill SET is_current=0, updated_at=? WHERE order_id=? AND is_current=1", (iso(now), oid))
    store.audit(conn, "sim_fill", oid, "recompute", {k: cur[k] for k in comparable},
                {k: vals.get(k) for k in comparable}, "system", "raw data changed or re-reconciled", now)
    _insert_fill(conn, oid, cur["revision"] + 1, vals, now)


def _fill_values(market, trade_date, o, res: rc.ReconcileResult, official, params, day_alerts) -> dict:
    s = lambda x: None if x is None else str(x)  # noqa: E731
    v = {
        "fill_status": res.fill_status, "bar_source": res.bar_source,
        "buy_price_exec": s(res.buy_price_exec), "buy_time": res.buy_time,
        "sell_price_exec": s(res.sell_price_exec), "sell_time": res.sell_time,
        "quantity_shares": o["quantity_shares"], "mae_pct": s(res.mae_pct), "mfe_pct": s(res.mfe_pct),
        "bars_to_exit": res.bars_to_exit, "flags": json.dumps(res.flags),
    }
    if official is not None:
        v.update(official_open=s(official.open), official_high=s(official.high), official_low=s(official.low),
                 official_close=s(official.close))
    if res.counterfactual:
        cf = res.counterfactual
        v.update(cf_open_to_close_pct=s(cf["cf_open_to_close_pct"]),
                 cf_open_hit_target=None if cf["cf_open_hit_target"] is None else int(cf["cf_open_hit_target"]),
                 cf_gap_pct=s(cf["cf_gap_pct"]))
    if res.fill_status in ("TAKE_PROFIT", "CLOSE_OUT"):
        q = o["quantity_shares"]
        c = cost_mod.compute_costs(market, res.buy_price_exec, res.sell_price_exec, q, res.fill_status, trade_date, params)
        pnl = cost_mod.trade_pnl(res.buy_price_exec, res.sell_price_exec, q, c)
        x = c.x100()
        v.update(buy_value_x100=x["buy_value"], sell_value_x100=x["sell_value"], fee_buy_x100=x["fee_buy"],
                 fee_sell_x100=x["fee_sell"], tax_x100=x["tax"], regulatory_fee_x100=x["regulatory_fee"],
                 slippage_x100=x["slippage"], cost_rule_x100=x["cost_rule"],
                 cost_conservative_x100=x["cost_conservative"], gross_pnl_x100=pnl.gross_x100,
                 net_pnl_x100=pnl.net_x100, net_pnl_rule_x100=pnl.net_rule_x100,
                 net_return_pct=str(pnl.net_return_pct))
        if c.tax_rate_expired:
            day_alerts.append(("critical", "TAX_RATE_EXPIRED",
                               "台股當沖證交稅優惠稅率已過期，已自動改用 0.3% 計算，請確認法規是否延長。", {}, ""))
    return v


def _completeness_note(res: rc.ReconcileResult, vref) -> dict:
    """Basis of the bar-source decision, kept in sim_fill.review_note for later checks."""
    keys = ("completeness", "bars_1m", "bar_volume_lots", "max_gap_minutes", "missing_reasons", "volume_undetermined",
            "completeness_5m", "bar_volume_lots_5m", "missing_reasons_5m")
    note = {k: res.notes[k] for k in keys if k in res.notes}
    note["bar_source"] = res.bar_source
    if vref is not None:
        note["volume_ref"] = vref.to_json()
    return note


def _insert_fill(conn, order_id, revision, vals, now):
    vals = dict(vals)
    hashes = vals.pop("_hashes", None)
    notes = vals.pop("_notes", None)
    if hashes or notes:
        rn = {"hashes": hashes or {}}
        if notes:
            rn["completeness"] = notes
        vals["review_note"] = json.dumps(rn, ensure_ascii=False)
    now_s = iso(now)
    cols = ["order_id", "revision", "is_current", *vals.keys(), "created_at", "updated_at"]
    conn.execute(f"INSERT INTO sim_fill ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                 (order_id, revision, 1, *vals.values(), now_s, now_s))


def _gate_alerts(conn, market, trade_date, info, params, now):
    d = info["detail"]
    zh = formatter.MARKET_ZH[market]
    for w in info["early"]:
        alerts.raise_alert(conn, now, market, trade_date, "critical", "GATE_EARLY_WARNING",
                           f"{zh}提前警示：{w['message']}（系統照常執行，是否停止由使用者決定）", w, key=w["code"])
    if d["is_checkpoint"]:
        alerts.raise_alert(conn, now, market, trade_date, "info", "GATE_CHECKPOINT",
                           f"{zh}第 {d['day_index']} 個交易日檢查節點：判定 {formatter.GATE_ZH[info['status']]}"
                           f"（系統持續執行，下一個檢查節點：第 {d['next_checkpoint']} 個交易日）",
                           {"gate_status": info["status"]}, push=True)
        if info["status"] == "fail":
            alerts.raise_alert(conn, now, market, trade_date, "warning", "GATE_FAIL_LINE",
                               f"{zh}已觸及淘汰線（F1–F3），系統照常執行並持續記錄，請檢討是否調整。", {})
    if market == "US" and d["day_index"] >= 20:
        gap = info["stats"]["data_gap_ratio"]
        if gap is not None and gap >= D(params.get("data_gap_ratio_threshold", "0.05")):
            alerts.raise_alert(conn, now, market, trade_date, "warning", "DATA_GAP_RATIO_HIGH",
                               f"美股資料缺漏比例 {gap * 100:.2f}% ≥ 5%，建議評估升級 Polygon.io（需使用者同意）。", {})
    fdr = info["stats"].get("fallback_daily_ratio")
    if fdr is not None and fdr > D(params.get("fallback_daily_alert_ratio", "0.05")):
        alerts.raise_alert(conn, now, market, trade_date, "warning", "FALLBACK_DAILY_RATIO_HIGH",
                           f"{zh}日線備援占比 {fdr * 100:.2f}% 超過 5%。", {})


# ---------------------------------------------------------------- manual review

def review_pending(conn, order_id: str, sell_price: str, reviewer: str, note: str, now: datetime) -> None:
    """Resolve a PENDING_REVIEW fill with a manually decided exit price (writes audit_log)."""
    o = conn.execute("SELECT * FROM daily_order WHERE order_id=?", (order_id,)).fetchone()
    cur = conn.execute("SELECT * FROM sim_fill WHERE order_id=? AND is_current=1", (order_id,)).fetchone()
    if o is None or cur is None or cur["fill_status"] != "PENDING_REVIEW":
        raise ValueError("order is not pending review")
    market, trade_date = o["market"], o["trade_date"]
    ver, params = store.active_config(conn, market, trade_date)
    buy = D(cur["buy_price_exec"]) if cur["buy_price_exec"] else D(o["buy_limit_price"])
    res = rc.ReconcileResult("CLOSE_OUT", buy_price_exec=buy, sell_price_exec=D(sell_price),
                             bar_source=cur["bar_source"], flags=json.loads(cur["flags"] or "[]"))
    with transaction(conn):
        vals = _fill_values(market, trade_date, dict(o), res, None, params, [])
        vals["reviewed_by"] = reviewer
        conn.execute("UPDATE sim_fill SET is_current=0, updated_at=? WHERE order_id=? AND is_current=1", (iso(now), order_id))
        _insert_fill(conn, order_id, cur["revision"] + 1, vals, now)
        conn.execute("UPDATE sim_fill SET review_note=? WHERE order_id=? AND is_current=1", (note, order_id))
        store.audit(conn, "sim_fill", order_id, "manual_review", {"fill_status": "PENDING_REVIEW"},
                    {"fill_status": "CLOSE_OUT", "sell_price_exec": sell_price}, reviewer, note, now)
        conn.execute("UPDATE alert SET resolved_at=?, resolved_by=? WHERE code='HALT_ANOMALY' AND market=? AND"
                     " trade_date=? AND resolved_at IS NULL", (iso(now), reviewer, market, trade_date))
        ledger.recompute_from(conn, market, trade_date, lambda d: store.active_config(conn, market, d), now,
                              actor=reviewer, reason="manual review")


# ---------------------------------------------------------------- weekly

def job_weekly(ctx: JobContext, market: str, trade_date: str) -> str:
    """market is 'ALL'; trade_date is the Saturday (Asia/Taipei) of the report."""
    conn = ctx.conn
    now = ctx.now()
    sat = date.fromisoformat(trade_date)
    mon = sat - timedelta(days=sat.weekday())
    sections = []
    for m in ("TW", "US"):
        pid = POOL_IDS[m]
        pool = store.get_pool(conn, m)
        week = [dict(r) for r in conn.execute(
            "SELECT * FROM pool_daily WHERE pool_id=? AND trade_date BETWEEN ? AND ? AND status IN ('settled','no_trade')"
            " ORDER BY trade_date", (pid, mon.isoformat(), sat.isoformat()))]
        last = conn.execute("SELECT * FROM strategy_stats_daily WHERE pool_id=? AND trade_date<=? ORDER BY trade_date DESC"
                            " LIMIT 1", (pid, sat.isoformat())).fetchone()
        eq = conn.execute("SELECT equity_close_x100 FROM pool_daily WHERE pool_id=? AND trade_date<=? AND"
                          " equity_close_x100 IS NOT NULL ORDER BY trade_date DESC LIMIT 1", (pid, sat.isoformat())).fetchone()
        sections.append({
            "market": m, "currency": MARKET_CURRENCY[m],
            "week_net_x100": sum(d.get("net_pnl_x100") or 0 for d in week),
            "equity_x100": eq[0] if eq else pool["initial_capital_x100"],
            "total_return": D(last["total_net_return_pct"]) if last and last["total_net_return_pct"] else None,
            "days": last["days_elapsed"] if last else 0, "filled": last["trades_filled"] if last else 0,
            "no_trade_days": last["no_trade_days"] if last else 0,
            "curve": [d["equity_close_x100"] for d in week],
            "filled_oc": last["filled_avg_open_close_pct"] if last else None,
            "nofill_cf": last["nofill_cf_avg_pct"] if last else None,
            "limit_down": last["limit_down_lock_count"] if last else 0, "halt": last["halt_count"] if last else 0,
            "fallback_daily": last["fallback_daily_count"] if last else 0,
            "close_mismatch": last["close_mismatch_count"] if last else 0,
            "gate_status": last["gate_status"] if last else "collecting",
            "gate_detail": json.loads(last["gate_detail_json"]) if last and last["gate_detail_json"] else None,
        })
    label = f"{mon.isoformat()}～{sat.isoformat()}"
    with transaction(conn):
        outbox.enqueue(conn, formatter.weekly_message(label, sections), now)
    keys = [f"ALL:{label}:weekly"]
    res = outbox.dispatch(conn, ctx.notifier, now, dry_run=ctx.dry_run, keys=keys, out=ctx.out if ctx.dry_run else None)
    ctx.previews += [r for r in res if r.get("dry_run")]
    return "skipped" if ctx.dry_run else "succeeded"
