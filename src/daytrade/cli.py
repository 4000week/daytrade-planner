"""Command line entry: python -m daytrade <command>.

Commands: init-db, bump-target, run-job, reconcile [--rerun], notify, recompute-from, review,
resolve-alert, replay, schedule, providers, providers-check. Nothing here starts a resident scheduler."""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime

from daytrade import calendar as cal
from daytrade import env

DEFAULT_DB = "data/daytrade.sqlite3"


class _HelpFormatter(argparse.HelpFormatter):
    def add_usage(self, usage, actions, groups, prefix=None):
        super().add_usage(usage, actions, groups, prefix="用法：" if prefix is None else prefix)

    def start_section(self, heading):
        super().start_section({"positional arguments": "位置引數", "options": "選項"}.get(heading, heading))


class _Parser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs, add_help=False, formatter_class=_HelpFormatter)
        self.add_argument("-h", "--help", action="help", help="顯示指令用法")

    def error(self, message):
        self.print_usage(sys.stderr)
        self.exit(2, f"{self.prog}：指令或參數有誤，請用 --help 查看用法。\n")


def _db_path(args) -> str:
    p = args.db or env.get("DAYTRADE_DB_PATH") or str(env.PROJECT_ROOT / DEFAULT_DB)
    return p


def _now() -> datetime:
    return datetime.now(cal.TAIPEI)


def _notifier(kind: str, dry_run: bool):
    if kind == "console":
        from daytrade.notify.console import ConsoleNotifier
        return ConsoleNotifier()
    if kind == "file":
        from daytrade.notify.file import FileNotifier
        return FileNotifier(env.PROJECT_ROOT / "logs" / "notify-archive.jsonl")
    from daytrade.notify.telegram import TelegramNotifier
    if dry_run:
        from daytrade.replay import NoHttpSession
        return TelegramNotifier.from_env(session=NoHttpSession())
    return TelegramNotifier.from_env()


def _open(args):
    from daytrade.db import store
    conn = store.connect(_db_path(args))
    if conn.execute("SELECT name FROM sqlite_master WHERE name='pool'").fetchone() is None:
        print("資料庫尚未初始化，請先執行 init-db。", file=sys.stderr)
        raise SystemExit(2)
    cal.load_overrides_from_db(conn)
    return conn


def cmd_init_db(args) -> int:
    from daytrade.db import store
    conn = store.connect(_db_path(args))
    store.init_db(conn, start_trade_date=args.start_date, now=_now(), pool_status=args.status)
    print(f"資料庫已初始化：{_db_path(args)}（起算日 {args.start_date or _now().date().isoformat()}）")
    return 0


def _market_data(conn):
    from daytrade.providers.service import LiveMarketData
    return LiveMarketData(conn=conn)


def cmd_run_job(args, force: bool = False) -> int:
    from daytrade.jobs import JobContext, run_job
    conn = _open(args)
    markets = ["TW", "US"] if args.market == "ALL" and args.job != "weekly" else [args.market]
    rc = 0
    for m in markets:
        d = args.date or (cal.market_today(m, _now()) if m != "ALL" else _now().date()).isoformat()
        ctx = JobContext(conn=conn, data=_market_data(conn), notifier=_notifier(args.notifier, args.dry_run),
                         now=_now, dry_run=args.dry_run, out=print, db_path=_db_path(args))
        st = run_job(ctx, m, d, args.job, force=force)
        print(json.dumps({"market": m, "trade_date": d, "job": args.job, "status": st}, ensure_ascii=False))
        rc |= 1 if st == "failed" else 0
    return rc


def cmd_reconcile(args) -> int:
    args.job = "reconcile"
    if not getattr(args, "rerun", False):
        return cmd_run_job(args)
    from daytrade.db import store
    conn = _open(args)
    bk = store.backup_db(conn, _db_path(args), now=_now())
    conn.close()
    print(f"已先備份資料庫：{bk}")
    print("重新對帳：已完成的交易日也會再跑一次（結果不同才寫入新版本，舊版本保留）。")
    return cmd_run_job(args, force=True)


def cmd_resolve_alert(args) -> int:
    from daytrade import alerts
    conn = _open(args)
    try:
        alerts.resolve_alert(conn, args.alert_id, args.by, args.note, _now())
    except KeyError:
        print(f"找不到警示：{args.alert_id}", file=sys.stderr)
        return 1
    print(f"已標記警示為已處理：{args.alert_id}（處理人 {args.by}）")
    return 0


def cmd_notify(args) -> int:
    from daytrade.notify import outbox
    conn = _open(args)
    if args.retry_failed:
        n = outbox.retry_failed(conn, _now())
        print(f"已將 {n} 則失敗推播重新排入外送匣。")
    res = outbox.dispatch(conn, _notifier(args.notifier, args.dry_run), _now(), dry_run=args.dry_run,
                          keys=args.key or None, out=print)
    if not res:
        print("外送匣沒有待送出的推播。")
    if not args.dry_run:
        for r in res:
            print(json.dumps(r, ensure_ascii=False))
    return 0


def cmd_recompute_from(args) -> int:
    from daytrade import ledger
    from daytrade.db import store
    conn = _open(args)
    bk = store.backup_db(conn, _db_path(args), now=_now())
    print(f"已先備份資料庫：{bk}")
    with store.transaction(conn):
        done = ledger.recompute_from(conn, args.market, args.date, lambda d: store.active_config(conn, args.market, d),
                                     _now(), actor=args.actor, reason=args.reason)
    print(f"已重算 {len(done)} 個交易日：{done}")
    return 0


def cmd_review(args) -> int:
    from daytrade.jobs import review_pending
    conn = _open(args)
    review_pending(conn, args.order_id, args.sell_price, args.reviewer, args.note, _now())
    print(f"已完成人工覆核：{args.order_id}，平倉價 {args.sell_price}")
    return 0


def cmd_replay(args) -> int:
    from daytrade.replay import run_replay
    if not args.dry_run:
        print("回放一律以 --dry-run 執行（不會真的送出推播）。")
    run_replay(days=args.days, db_path=args.db, engine_check=not args.no_engine_check)
    return 0


def cmd_schedule(args) -> int:
    from daytrade import scheduler
    print("排程定義（Phase 1 僅提供工作進入點，排程尚未啟用；本指令不會啟動任何常駐程式）：")
    for row in scheduler.describe(_now()):
        print(f"  {row['name']:<28} {row['timezone']:<17} {row['local_time']}  下一次：{row['next_fire_local']}"
              f"（台北 {row['next_fire_taipei'][:16]}）")
    return 0


def cmd_providers(args) -> int:
    from daytrade.providers.service import LiveMarketData
    from daytrade.notify.telegram import TelegramNotifier
    st = LiveMarketData().provider_status()
    tg = TelegramNotifier.from_env()
    st["telegram"] = "設定完整" if tg.config_problem() is None else f"未完成設定（{tg.config_problem()}）"
    for k, v in st.items():
        print(f"{k:<10} {v}")
    return 0


def cmd_providers_check(args) -> int:
    from daytrade.providers.check import check_providers
    return check_providers(_now())



def cmd_bump_target(args) -> int:
    from daytrade import config as cfg
    from daytrade.db import store
    conn = _open(args)
    dry_run = (not args.apply) or args.dry_run
    markets = ("TW", "US") if args.market == "ALL" else (args.market,)
    try:
        rows = store.bump_target_multiplier(
            conn, args.multiplier, _now(), markets=markets, dry_run=dry_run,
            approved_by=args.approved_by, change_reason=args.reason,
            backup_path=None if dry_run else _db_path(args))
    except cfg.ConfigError as exc:
        print(f"無法更新策略參數：{exc}", file=sys.stderr)
        return 1
    if dry_run:
        print("預覽（未寫入資料庫）：")
    else:
        print("已寫入資料庫：")
    for r in rows:
        mzh = "台股" if r["market"] == "TW" else "美股"
        if r["action"] == "unchanged":
            print(f"  {mzh}：下一個交易日 {r['effective_from']} 已是策略版本 v{r['config_version']}、"
                  f"target_multiplier={r['target_multiplier']}，不必新增。")
        elif dry_run:
            print(f"  {mzh}：將新增策略版本 v{r['config_version']}，自 {r['effective_from']} 起"
                  f" target_multiplier={r['target_multiplier']}（現行 v{r['previous_version']} 為 "
                  f"{r['previous_multiplier']}，截止日改為 {r['previous_effective_to']}）。")
        else:
            print(f"  {mzh}：已新增策略版本 v{r['config_version']}，自 {r['effective_from']} 起"
                  f" target_multiplier={r['target_multiplier']}（原 v{r['previous_version']} 截止日"
                  f" {r['previous_effective_to']}）。已鎖定掛單與歷史成交不會被改寫。")
        print(json.dumps(r, ensure_ascii=False))
    if dry_run and any(r["action"] == "insert" for r in rows):
        print("未加 --apply，沒有寫入。確認後請執行：daytrade bump-target --multiplier "
              f"{args.multiplier} --apply")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = _Parser(prog="daytrade", description="台美股無盯盤當沖紙上模擬（Phase 1）")
    p.add_argument("--db", help="SQLite 檔案路徑（預設 data/daytrade.sqlite3）")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("init-db", help="建立資料表、預設策略參數與資金池")
    s.add_argument("--start-date", help="起算交易日 YYYY-MM-DD")
    s.add_argument("--status", default="shadow", choices=["shadow", "active"])
    s.set_defaults(fn=cmd_init_db)

    for name, fn in (("run-job", cmd_run_job), ("reconcile", cmd_reconcile)):
        s = sub.add_parser(name, help="執行單一工作" if name == "run-job" else "執行盤後對帳")
        s.add_argument("--market", required=True, choices=["TW", "US", "ALL"])
        if name == "run-job":
            s.add_argument("--job", required=True,
                           choices=["prepare", "lock", "notify_pre", "reconcile", "notify_post", "weekly"])
        s.add_argument("--date", help="交易日（市場當地日期）")
        s.add_argument("--dry-run", action="store_true", help="只預覽推播，不向 Telegram 發出請求")
        s.add_argument("--notifier", default="telegram", choices=["telegram", "console", "file"])
        if name == "reconcile":
            s.add_argument("--rerun", action="store_true",
                           help="重新對帳已完成的交易日（先自動備份資料庫，再強制重跑盤後對帳；"
                                "結果不同才寫入新版本，舊版本保留）")
        s.set_defaults(fn=fn)

    s = sub.add_parser("resolve-alert", help="將警示標記為已處理（寫入稽核紀錄）")
    s.add_argument("--alert-id", required=True, help="警示代號，例如 DATA_MISSING_1M:TW:2026-12-03:2492")
    s.add_argument("--by", required=True, help="處理人")
    s.add_argument("--note", default="", help="處理說明")
    s.set_defaults(fn=cmd_resolve_alert)

    s = sub.add_parser("notify", help="送出外送匣中的推播")
    s.add_argument("--dry-run", action="store_true")
    s.add_argument("--retry-failed", action="store_true", help="把失敗的推播重新排入外送匣")
    s.add_argument("--key", action="append", help="只處理指定 dedupe_key")
    s.add_argument("--notifier", default="telegram", choices=["telegram", "console", "file"])
    s.set_defaults(fn=cmd_notify)

    s = sub.add_parser("recompute-from", help="從某個交易日起重算淨值與統計（先自動備份）")
    s.add_argument("--market", required=True, choices=["TW", "US"])
    s.add_argument("--date", required=True)
    s.add_argument("--actor", default="system")
    s.add_argument("--reason", default="manual recompute")
    s.set_defaults(fn=cmd_recompute_from)

    s = sub.add_parser("review", help="人工覆核 PENDING_REVIEW（停牌等）")
    s.add_argument("--order-id", required=True)
    s.add_argument("--sell-price", required=True)
    s.add_argument("--reviewer", required=True)
    s.add_argument("--note", default="")
    s.set_defaults(fn=cmd_review)

    s = sub.add_parser("replay", help="以近幾天真實行情回放（獨立測試資料庫，dry-run）")
    s.add_argument("--days", type=int, default=7, help="回放日曆天數（預設 7 天）")
    s.add_argument("--db", default=argparse.SUPPRESS, help="回放用的 SQLite 檔案路徑")
    s.add_argument("--dry-run", action="store_true", help="預覽推播，回放一律採用此模式")
    s.add_argument("--no-engine-check", action="store_true", help="只回放選股模式")
    s.set_defaults(fn=cmd_replay)

    s = sub.add_parser("schedule", help="列出排程定義與下一次觸發時間（不啟動）")
    s.set_defaults(fn=cmd_schedule)

    s = sub.add_parser("providers", help="顯示資料源與推播設定狀態（不顯示任何金鑰）")
    s.set_defaults(fn=cmd_providers)

    s = sub.add_parser("providers-check", help="以唯讀行情請求檢查各資料源")
    s.set_defaults(fn=cmd_providers_check)

    s = sub.add_parser("bump-target", help="為既有資料庫新增停利倍數的策略版本（預設只預覽，需 --apply 才寫入）")
    s.add_argument("--multiplier", default="1.02", help="目標賣價倍數（預設 1.02，即 +2%%）")
    s.add_argument("--market", default="ALL", choices=["TW", "US", "ALL"], help="市場（預設兩個市場都處理）")
    s.add_argument("--apply", action="store_true", help="實際寫入新的 strategy_config 版本（會先備份資料庫）")
    s.add_argument("--dry-run", action="store_true", help="只預覽、不寫入（預設就是預覽）")
    s.add_argument("--approved-by", default="中肯", help="核准人")
    s.add_argument("--reason", default=None, help="變更說明")
    s.set_defaults(fn=cmd_bump_target)

    return p


def main(argv: list[str] | None = None) -> int:
    env.load_dotenv()
    args = build_parser().parse_args(argv)
    return int(args.fn(args) or 0)


if __name__ == "__main__":
    raise SystemExit(main())
