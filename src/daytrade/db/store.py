"""SQLite access: connection (WAL, foreign keys), transactions, init, job lease, backup."""
from __future__ import annotations

import contextlib
import copy
import hashlib
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from daytrade import config as cfg
from daytrade.money import D, to_x100

SCHEMA_PATH = Path(__file__).with_name("schema.sql")

DEFAULT_APP_SETTINGS = {
    "notify.parse_mode": ("HTML", "Telegram 解析模式"),
    "notify.quiet_hours": ("00:00-07:30@Asia/Taipei", "台北靜音時段"),
    "notify.us_post_market_silent": ("true", "美股盤後推播一律靜音（定案 D6）"),
    "notify.require_thread_id": ("true", "沒有 message_thread_id 時拒絕送出"),
}

POOL_IDS = {"TW": "TW-MAIN", "US": "US-MAIN"}


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        raise ValueError("naive datetime not allowed")
    return dt.isoformat(timespec="seconds")


class Connection(sqlite3.Connection):
    """sqlite3 connection that tracks nested transaction depth."""
    _tx_depth = 0


def connect(path: str | Path) -> sqlite3.Connection:
    p = Path(path)
    if str(p) != ":memory:":
        p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p), isolation_level=None, timeout=30, factory=Connection)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    if str(p) != ":memory:":
        conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 30000")
    conn._tx_depth = 0  # type: ignore[attr-defined]
    return conn


@contextlib.contextmanager
def transaction(conn: sqlite3.Connection):
    """Atomic block; nested calls use savepoints."""
    depth = getattr(conn, "_tx_depth", 0)
    if depth == 0:
        conn.execute("BEGIN IMMEDIATE")
    else:
        conn.execute(f"SAVEPOINT sp{depth}")
    conn._tx_depth = depth + 1  # type: ignore[attr-defined]
    try:
        yield conn
    except BaseException:
        conn._tx_depth = depth  # type: ignore[attr-defined]
        if depth == 0:
            conn.execute("ROLLBACK")
        else:
            conn.execute(f"ROLLBACK TO sp{depth}")
            conn.execute(f"RELEASE sp{depth}")
        raise
    else:
        conn._tx_depth = depth  # type: ignore[attr-defined]
        if depth == 0:
            conn.execute("COMMIT")
        else:
            conn.execute(f"RELEASE sp{depth}")


def init_db(conn: sqlite3.Connection, start_trade_date: str | None = None,
            now: datetime | None = None, pool_status: str = "active",
            params_override: dict | None = None) -> None:
    now_s = iso(now or utc_now())
    conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
    start = start_trade_date or (now or utc_now()).date().isoformat()
    with transaction(conn):
        for key, (val, desc) in DEFAULT_APP_SETTINGS.items():
            conn.execute(
                "INSERT INTO app_setting (setting_key, setting_value, description, updated_by, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?) ON CONFLICT(setting_key) DO NOTHING",
                (key, val, desc, "system", now_s, now_s))
        for version, market in ((1, "TW"), (2, "US")):
            params = cfg.default_params(market)
            if params_override and market in params_override:
                _deep_update(params, params_override[market])
            cfg.validate(params)
            conn.execute(
                "INSERT INTO strategy_config (config_version, market, params_json, effective_from, effective_to,"
                " approved_by, change_reason, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)"
                " ON CONFLICT(config_version) DO NOTHING",
                (version, market, cfg.dumps(params), start, None, "中肯", "Phase 1 初始版本", now_s, now_s))
            cap = to_x100(D(params["initial_capital"]))
            conn.execute(
                "INSERT INTO pool (pool_id, market, currency, initial_capital_x100, start_trade_date, status,"
                " display_name, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)"
                " ON CONFLICT(pool_id) DO NOTHING",
                (POOL_IDS[market], market, params["currency"], cap, start, pool_status,
                 "台股主帳" if market == "TW" else "美股主帳", now_s, now_s))


def _deep_update(base: dict, upd: dict) -> None:
    for k, v in upd.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            _deep_update(base[k], v)
        else:
            base[k] = v


def active_config(conn, market: str, trade_date: str) -> tuple[int, dict]:
    row = conn.execute(
        "SELECT config_version, params_json FROM strategy_config WHERE market=? AND effective_from<=?"
        " AND (effective_to IS NULL OR effective_to>=?) ORDER BY config_version DESC LIMIT 1",
        (market, trade_date, trade_date)).fetchone()
    if row is None:
        row = conn.execute(
            "SELECT config_version, params_json FROM strategy_config WHERE market=? AND effective_to IS NULL"
            " ORDER BY config_version DESC LIMIT 1", (market,)).fetchone()
    if row is None:
        raise cfg.ConfigError(f"no strategy_config for {market}")
    params = cfg.loads(row["params_json"])
    cfg.validate(params)
    return int(row["config_version"]), params


def _market_key(market: str) -> str:
    return "tw" if market == "TW" else "us"


def normalize_multiplier(value) -> str:
    """Return a decimal string; rejects values that are not a finite number > 1."""
    try:
        d = Decimal(str(value).strip())
    except Exception as exc:
        raise cfg.ConfigError(f"invalid target_multiplier: {value!r}") from exc
    if not d.is_finite() or d <= 1:
        raise cfg.ConfigError("target_multiplier must be a number greater than 1")
    return format(d, "f")


def _multiplier_pct_label(mul: str) -> str:
    pct = (Decimal(mul) - 1) * 100
    if pct == pct.to_integral_value():
        return f"+{int(pct)}%"
    return f"+{pct.normalize()}%"


def bump_target_multiplier(conn: sqlite3.Connection, multiplier, now: datetime, *,
                           markets: tuple[str, ...] = ("TW", "US"), dry_run: bool = True,
                           approved_by: str = "中肯", change_reason: str | None = None,
                           backup_path: str | Path | None = None) -> list[dict]:
    """Insert a new strategy_config version per market with only target_multiplier changed.

    Copies every other parameter from the version that would be active on the next
    trading day. effective_from is that next trading day (each market's calendar,
    relative to `now`). Already-locked orders and historical fills are not touched.
    If that next day already uses the requested multiplier, the market is left
    unchanged (safe to run twice). dry_run=True writes nothing.
    """
    from daytrade import calendar as cal

    mul = normalize_multiplier(multiplier)
    reason = change_reason or f"停利改為 {_multiplier_pct_label(mul)}"
    cal.load_overrides_from_db(conn)
    planned: list[dict] = []
    for market in markets:
        if market not in ("TW", "US"):
            raise cfg.ConfigError(f"unknown market {market}")
        today = cal.market_today(market, now)
        eff = cal.next_trading_day(market, today)
        eff_s = eff.isoformat()
        close_s = (eff - timedelta(days=1)).isoformat()
        ver, params = active_config(conn, market, eff_s)
        key = _market_key(market)
        current = normalize_multiplier(params[key]["target_multiplier"])
        row = {
            "market": market,
            "action": "unchanged",
            "config_version": ver,
            "previous_version": ver,
            "effective_from": eff_s,
            "previous_effective_to": close_s,
            "previous_multiplier": current,
            "target_multiplier": mul,
            "written": False,
        }
        if Decimal(current) == Decimal(mul):
            planned.append(row)
            continue
        new_params = copy.deepcopy(params)
        new_params[key]["target_multiplier"] = mul
        cfg.validate(new_params)
        row["action"] = "insert"
        row["params"] = new_params
        planned.append(row)

    next_ver = int(conn.execute("SELECT COALESCE(MAX(config_version), 0) FROM strategy_config").fetchone()[0])
    for row in planned:
        if row["action"] == "insert":
            next_ver += 1
            row["config_version"] = next_ver

    if dry_run or not any(r["action"] == "insert" for r in planned):
        return [{k: v for k, v in r.items() if k != "params"} for r in planned]

    now_s = iso(now)
    if backup_path is not None:
        backup_db(conn, backup_path, now=now)
    with transaction(conn):
        for row in planned:
            if row["action"] != "insert":
                continue
            prev = row["previous_version"]
            conn.execute(
                "UPDATE strategy_config SET effective_to=?, updated_at=? WHERE config_version=? AND market=?"
                " AND (effective_to IS NULL OR effective_to>=?)",
                (row["previous_effective_to"], now_s, prev, row["market"], row["effective_from"]))
            conn.execute(
                "INSERT INTO strategy_config (config_version, market, params_json, effective_from, effective_to,"
                " approved_by, change_reason, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (row["config_version"], row["market"], cfg.dumps(row["params"]), row["effective_from"], None,
                 approved_by, reason, now_s, now_s))
            audit(conn, "strategy_config", f"{row['market']}:{row['config_version']}", "insert",
                  {"config_version": prev, "target_multiplier": row["previous_multiplier"]},
                  {"config_version": row["config_version"], "effective_from": row["effective_from"],
                   "target_multiplier": mul, "change_reason": reason},
                  approved_by, reason, now)
            row["written"] = True
    return [{k: v for k, v in r.items() if k != "params"} for r in planned]



def get_pool(conn, market: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM pool WHERE pool_id=?", (POOL_IDS[market],)).fetchone()
    if row is None:
        raise RuntimeError("pool missing; run init-db first")
    return row


def get_setting(conn, key: str, default: str | None = None) -> str | None:
    r = conn.execute("SELECT setting_value FROM app_setting WHERE setting_key=?", (key,)).fetchone()
    return r[0] if r else default


def content_hash(payload) -> str:
    s = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def audit(conn, entity: str, entity_key: str, action: str, before, after, actor: str,
          reason: str, now: datetime) -> None:
    now_s = iso(now)
    aid = f"{entity}:{entity_key}:{action}:{now_s}:{content_hash([before, after])[:10]}"
    conn.execute(
        "INSERT INTO audit_log (audit_id, entity, entity_key, action, before_json, after_json, actor, reason, created_at)"
        " VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(audit_id) DO NOTHING",
        (aid, entity, entity_key, action,
         None if before is None else json.dumps(before, ensure_ascii=False, default=str),
         None if after is None else json.dumps(after, ensure_ascii=False, default=str),
         actor, reason, now_s))


# ---------------------------------------------------------------- job lease

def acquire_job(conn, market: str, trade_date: str, job_type: str, now: datetime,
                lease_seconds: int = 900, force: bool = False) -> str:
    """Returns 'acquired', 'done' (already succeeded/skipped) or 'busy' (lease held).
    force=True re-acquires a finished job (manual re-run); a held lease is still 'busy'."""
    key = f"{market}:{trade_date}:{job_type}"
    now_s = iso(now)
    lease = iso(now + timedelta(seconds=lease_seconds))
    with transaction(conn):
        row = conn.execute("SELECT status, lease_until, attempt FROM job_run WHERE job_key=?", (key,)).fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO job_run (job_key, market, trade_date, job_type, status, attempt, started_at,"
                " lease_until, created_at, updated_at) VALUES (?,?,?,?, 'running', 1, ?, ?, ?, ?)",
                (key, market, trade_date, job_type, now_s, lease, now_s, now_s))
            return "acquired"
        if row["status"] in ("succeeded", "skipped") and not force:
            return "done"
        if row["status"] == "running" and row["lease_until"] and \
                datetime.fromisoformat(row["lease_until"]) > now:
            return "busy"
        conn.execute(
            "UPDATE job_run SET status='running', attempt=attempt+1, started_at=?, finished_at=NULL,"
            " lease_until=?, error=NULL, updated_at=? WHERE job_key=?", (now_s, lease, now_s, key))
        return "acquired"


def finish_job(conn, market: str, trade_date: str, job_type: str, status: str, now: datetime,
               error: str | None = None) -> None:
    key = f"{market}:{trade_date}:{job_type}"
    now_s = iso(now)
    with transaction(conn):
        conn.execute(
            "UPDATE job_run SET status=?, finished_at=?, lease_until=NULL, error=?, updated_at=? WHERE job_key=?",
            (status, now_s, error, now_s, key))


def job_status(conn, market: str, trade_date: str, job_type: str) -> str | None:
    r = conn.execute("SELECT status FROM job_run WHERE job_key=?",
                     (f"{market}:{trade_date}:{job_type}",)).fetchone()
    return r[0] if r else None


# ---------------------------------------------------------------- backup

def backup_db(conn, db_path: str | Path, backup_dir: str | Path | None = None, keep: int = 30,
              now: datetime | None = None) -> Path | None:
    p = Path(db_path)
    if str(p) == ":memory:":
        return None
    bdir = Path(backup_dir) if backup_dir else p.parent / "backups"
    bdir.mkdir(parents=True, exist_ok=True)
    stamp = (now or utc_now()).strftime("%Y%m%dT%H%M%S%f")
    dest = bdir / f"{p.stem}-{stamp}.sqlite3"
    target = sqlite3.connect(str(dest))
    try:
        conn.backup(target)
    finally:
        target.close()
    files = sorted(bdir.glob(f"{p.stem}-*.sqlite3"))
    for old in files[:-keep]:
        old.unlink(missing_ok=True)
    return dest
