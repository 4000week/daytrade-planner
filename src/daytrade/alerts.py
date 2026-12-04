"""Alert recording (alert table), local log, and optional push via outbox."""
from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path

from daytrade import env
from daytrade.db.store import iso

# Codes about notification delivery itself are never pushed (would loop).
NO_PUSH_CODES = {"NOTIFY_THREAD_MISSING", "NOTIFY_FAILED", "NOTIFY_CONFIG_MISSING"}

SEVERITY_ZH = {"info": "資訊", "warning": "注意", "critical": "嚴重"}


def log_dir() -> Path:
    d = os.environ.get("DAYTRADE_LOG_DIR")
    return Path(d) if d else env.PROJECT_ROOT / "logs"


def local_log(event: str, payload: dict, now: datetime) -> None:
    p = log_dir()
    p.mkdir(parents=True, exist_ok=True)
    line = json.dumps({"at": iso(now), "event": event, **payload}, ensure_ascii=False, default=str)
    with open(p / "daytrade.log", "a", encoding="utf-8") as fh:
        fh.write(env.redact(line) + "\n")


def raise_alert(conn, now: datetime, market: str | None, trade_date: str | None, severity: str, code: str,
                message: str, context: dict | None = None, key: str = "", push: bool = True) -> bool:
    """Insert alert (idempotent by alert_id). Returns True if newly created."""
    alert_id = f"{code}:{market or 'ALL'}:{trade_date or '-'}:{key}"
    now_s = iso(now)
    cur = conn.execute(
        "INSERT INTO alert (alert_id, market, trade_date, severity, code, message, context_json, created_at, updated_at)"
        " VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(alert_id) DO NOTHING",
        (alert_id, market, trade_date, severity, code, env.redact(message),
         env.redact(json.dumps(context or {}, ensure_ascii=False, default=str)), now_s, now_s))
    created = cur.rowcount == 1
    if created:
        local_log("alert", {"alert_id": alert_id, "severity": severity, "code": code, "message": message}, now)
    if created and push and severity in ("warning", "critical") and code not in NO_PUSH_CODES:
        from daytrade.notify import formatter, outbox
        msg = formatter.alert_message(alert_id, market or "ALL", trade_date, severity, code, message)
        outbox.enqueue(conn, msg, now)
    return created


def resolve_alert(conn, alert_id: str, resolved_by: str, note: str, now: datetime) -> dict:
    """Mark an alert as handled: fills resolved_at / resolved_by, merges the note into
    context_json.resolution_note and writes audit_log. Raises KeyError if not found."""
    from daytrade.db import store
    row = conn.execute("SELECT * FROM alert WHERE alert_id=?", (alert_id,)).fetchone()
    if row is None:
        raise KeyError(alert_id)
    try:
        ctx = json.loads(row["context_json"] or "{}")
    except ValueError:
        ctx = {"original_context": row["context_json"]}
    if not isinstance(ctx, dict):
        ctx = {"original_context": ctx}
    if note:
        ctx["resolution_note"] = note
    now_s = iso(now)
    before = {"resolved_at": row["resolved_at"], "resolved_by": row["resolved_by"]}
    after = {"resolved_at": now_s, "resolved_by": resolved_by, "resolution_note": note}
    with store.transaction(conn):
        conn.execute("UPDATE alert SET resolved_at=?, resolved_by=?, context_json=?, updated_at=? WHERE alert_id=?",
                     (now_s, resolved_by, env.redact(json.dumps(ctx, ensure_ascii=False, default=str)), now_s,
                      alert_id))
        store.audit(conn, "alert", alert_id, "resolve", before, after, resolved_by, note, now)
    return after


def open_alerts(conn, market: str | None = None) -> list[dict]:
    q = "SELECT * FROM alert WHERE resolved_at IS NULL"
    args: tuple = ()
    if market:
        q += " AND market=?"
        args = (market,)
    return [dict(r) for r in conn.execute(q + " ORDER BY created_at", args)]
