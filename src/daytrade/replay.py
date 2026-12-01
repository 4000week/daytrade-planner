"""Replay of the last N days on real TWSE + yfinance data into a separate DB.

Runs, per market and trading day, prepare -> lock -> notify_pre (dry-run) ->
reconcile -> notify_post (dry-run) with a simulated clock. Also runs the
"engine-check" mode (fixed liquid symbols) because historical pre-market
screening cannot be fully rebuilt (seed universe, current market caps,
catalyst news history)."""
from __future__ import annotations

import json
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path

from daytrade import calendar as cal
from daytrade import env
from daytrade.db import store
from daytrade.jobs import JobContext, run_job
from daytrade.money import MARKET_CURRENCY, fmt_money
from daytrade.notify.telegram import TelegramNotifier
from daytrade.providers.service import LiveMarketData

JOB_TIMES = {
    "TW": {"prepare": "07:30", "lock": "08:30", "notify_pre": "08:35", "reconcile": "14:30", "notify_post": "14:35"},
    "US": {"prepare": "08:45", "lock": "09:20", "notify_pre": "09:21", "reconcile": "16:20", "notify_post": "16:25"},
}


class NoHttpSession:
    """Guard: any attempt to POST in dry-run raises."""

    def post(self, *a, **k):  # pragma: no cover - only hit on a bug
        raise RuntimeError("dry-run: HTTP is forbidden")

    get = post


class Clock:
    def __init__(self, t: datetime):
        self.t = t

    def __call__(self) -> datetime:
        return self.t


def replay_dates(market: str, now: datetime, days: int) -> list[str]:
    local_now = now.astimezone(cal.TZ[market])
    end = local_now.date()
    out = []
    for i in range(days - 1, -1, -1):
        d = end - timedelta(days=i)
        if not cal.is_trading_day(market, d):
            continue
        rec_time = cal.local_dt(market, d, JOB_TIMES[market]["reconcile"])
        if rec_time > now:
            continue  # session not finished yet
        out.append(d.isoformat())
    return out


def _carry_raw_cache(paths: list[Path]) -> list[tuple]:
    """Keep successful historical raw TWSE responses from a previous replay (dates before today)."""
    rows: dict = {}
    for p in paths:
        if not p.exists():
            continue
        try:
            c = store.connect(p)
            for r in c.execute("SELECT * FROM raw_source_snapshot"):
                rows[r["snapshot_id"]] = tuple(r)
            c.close()
        except Exception:
            continue
    return list(rows.values())


def _run_mode(db_path: Path, engine: bool, markets: list[str], dates: dict, now: datetime, out, log_all,
              carried: list | None = None) -> dict:
    conn = store.connect(db_path)
    first = min(d for m in markets for d in dates[m]) if any(dates[m] for m in markets) else now.date().isoformat()
    store.init_db(conn, start_trade_date=first, now=now, pool_status="shadow")
    today = now.astimezone(cal.TAIPEI).date().isoformat()
    with store.transaction(conn):
        for r in carried or []:
            if r[3] < today:  # as_of: only closed-out historical data is reusable
                conn.execute("INSERT INTO raw_source_snapshot VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING", r)
    clock = Clock(now)
    data = LiveMarketData(conn=conn, now_fn=lambda: now, today=now.astimezone(cal.TAIPEI).date().isoformat())
    notifier = TelegramNotifier.from_env(session=NoHttpSession())
    previews: list = []
    ctx = JobContext(conn=conn, data=data, notifier=notifier, now=clock, dry_run=True, out=lambda s: None,
                     db_path=str(db_path), engine_check=engine, backup=False, previews=previews)
    result = {"mode": "engine_check" if engine else "screening", "db": str(db_path), "markets": {}}
    for m in markets:
        job_log = []
        preview_start = len(previews)
        for d in dates[m]:
            if m == "TW":
                try:
                    if data.twse.daily_quotes(d) is None:
                        cal.set_override("TW", d, False)
                        job_log.append({"date": d, "note": "證交所無當日行情，視為休市"})
                        continue
                except Exception as exc:  # TWSE down: keep calendar, jobs will degrade
                    job_log.append({"date": d, "note": f"證交所查詢失敗：{env.redact(str(exc))}"})
            for job in ("prepare", "lock", "notify_pre", "reconcile", "notify_post"):
                clock.t = cal.local_dt(m, d, JOB_TIMES[m][job])
                st = run_job(ctx, m, d, job)
                job_log.append({"date": d, "job": job, "status": st})
        market_summary = _summarize(conn, m, dates[m], job_log)
        market_previews = previews[preview_start:]
        market_summary["dry_run_notifications"] = len(market_previews)
        market_summary["dry_run_blocked"] = sum(not p["preview"].get("would_send") for p in market_previews)
        result["markets"][m] = market_summary
    # weekly report preview (dry-run) for the coming Saturday
    sat = now.astimezone(cal.TAIPEI).date()
    sat = sat + timedelta(days=(5 - sat.weekday()) % 7)
    clock.t = cal.local_dt("TW", sat, "10:00")
    run_job(ctx, "ALL", sat.isoformat(), "weekly")
    result["dry_run_notifications"] = len(previews)
    result["dry_run_blocked"] = sum(1 for p in previews if not p["preview"].get("would_send"))
    result["blocked_reason"] = next((p["preview"].get("blocked_reason") for p in previews
                                     if not p["preview"].get("would_send")), None)
    result["provider_status"] = data.provider_status()
    result["provider_errors"] = [env.redact(x) for x in data.log[:30]]
    result["provider_error_count"] = len(data.log)
    log_all.append({"mode": result["mode"], "previews": previews})
    conn.close()
    return result


def _summarize(conn, market: str, dates: list[str], job_log: list) -> dict:
    pid = store.POOL_IDS[market]
    orders = conn.execute("SELECT COUNT(*) FROM daily_order WHERE market=?", (market,)).fetchone()[0]
    fills = conn.execute("SELECT f.fill_status, f.flags FROM sim_fill f JOIN daily_order o ON o.order_id=f.order_id"
                         " WHERE o.market=? AND f.is_current=1", (market,)).fetchall()
    st = Counter(r[0] for r in fills)
    fl = Counter(x for r in fills for x in json.loads(r[1] or "[]"))
    days = [dict(r) for r in conn.execute("SELECT trade_date, status, no_trade_reason, equity_open_x100,"
                                          " equity_close_x100, net_pnl_x100 FROM pool_daily WHERE pool_id=?"
                                          " ORDER BY trade_date", (pid,))]
    last = next((d["equity_close_x100"] for d in reversed(days) if d["equity_close_x100"] is not None), None)
    cur = MARKET_CURRENCY[market]
    pool = store.get_pool(conn, market)
    alerts = Counter(r[0] for r in conn.execute("SELECT code FROM alert WHERE market=?", (market,)))
    return {
        "trade_dates": dates, "trading_days_replayed": len(days),
        "orders": orders, "fill_status": dict(st), "flags": dict(fl),
        "days": [{**d, "equity_close": fmt_money(d["equity_close_x100"], cur) if d["equity_close_x100"] is not None else None}
                 for d in days],
        "final_equity_x100": last if last is not None else pool["initial_capital_x100"],
        "final_equity": fmt_money(last if last is not None else pool["initial_capital_x100"], cur),
        "alerts": dict(alerts),
        "failed_jobs": [j for j in job_log if j.get("status") == "failed"],
        "notes": [j for j in job_log if "note" in j],
    }


def run_replay(days: int = 7, db_path: str | None = None, engine_check: bool = True,
               now: datetime | None = None, out=print, output_dir: str | Path | None = None) -> dict:
    now = now or datetime.now(cal.TAIPEI)
    stamp = now.astimezone(cal.TAIPEI).strftime("%Y%m%d")
    db = Path(db_path) if db_path else env.PROJECT_ROOT / "data" / "replay" / f"replay-{stamp}.sqlite3"
    carried = _carry_raw_cache([db, db.with_name(db.stem + "-engine.sqlite3")])
    for p in (db, db.with_name(db.stem + "-engine.sqlite3")):
        for suffix in ("", "-wal", "-shm"):
            q = Path(str(p) + suffix)
            if q.exists():
                q.unlink()  # replay DBs are disposable test databases
    markets = ["TW", "US"]
    dates = {m: replay_dates(m, now, days) for m in markets}
    log_all: list = []
    out(f"回放期間（近 {days} 天）：台股 {dates['TW']}；美股 {dates['US']}")
    if carried:
        out(f"沿用先前回放已取得的原始資料 {len(carried)} 筆（減少對證交所的請求）")
    results = [_run_mode(db, False, markets, dates, now, out, log_all, carried)]
    cal.clear_overrides()
    if engine_check:
        results.append(_run_mode(db.with_name(db.stem + "-engine.sqlite3"), True, markets, dates, now, out, log_all,
                                 carried))
        cal.clear_overrides()
    summary = {"generated_at": now.isoformat(timespec="seconds"), "days": days, "dates": dates, "runs": results,
               "dry_run": True, "telegram_http_requests": 0}
    od = Path(output_dir) if output_dir else env.PROJECT_ROOT / "replay-output"
    od.mkdir(parents=True, exist_ok=True)
    (od / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    with open(od / "previews.jsonl", "w", encoding="utf-8") as fh:
        for block in log_all:
            for p in block["previews"]:
                fh.write(json.dumps({"mode": block["mode"], **p}, ensure_ascii=False, default=str) + "\n")
    out(format_summary(summary))
    return summary


def format_summary(summary: dict) -> str:
    lines = ["", "=== 回放摘要 ==="]
    for r in summary["runs"]:
        mode = "選股模式" if r["mode"] == "screening" else "引擎檢查模式"
        lines.append(f"[{mode}] 資料庫：{r['db']}")
        for m, s in r["markets"].items():
            lines.append(f"  {'台股' if m == 'TW' else '美股'}：回放交易日 {s['trading_days_replayed']} 天｜掛單 {s['orders']} 筆"
                         f"｜成交狀態 {s['fill_status'] or '無'}｜旗標 {s['flags'] or '無'}｜期末淨值 {s['final_equity']}"
                         f"｜推播預覽 {s['dry_run_notifications']} 則（被阻斷 {s['dry_run_blocked']} 則）")
            for d in s["days"]:
                lines.append(f"    {d['trade_date']} {d['status']} {d['no_trade_reason'] or ''} 期末 {d['equity_close'] or '—'}")
            if s["failed_jobs"]:
                lines.append(f"    失敗工作：{s['failed_jobs']}")
            for n in s["notes"]:
                lines.append(f"    備註：{n['date']} {n['note']}")
        lines.append(f"  dry-run 推播預覽 {r['dry_run_notifications']} 則（被阻斷 {r['dry_run_blocked']} 則"
                     f"{'，原因 ' + r['blocked_reason'] if r['blocked_reason'] else ''}）")
        lines.append(f"  資料源狀態：{r['provider_status']}；資料源錯誤 {r['provider_error_count']} 筆")
    lines.append("摘要已寫入 replay-output/summary.json")
    return "\n".join(lines)
