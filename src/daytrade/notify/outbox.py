"""notification_outbox: enqueue (dedupe by key) and dispatch (send once)."""
from __future__ import annotations

import json
from datetime import datetime
from typing import Callable

from daytrade import alerts, env
from daytrade.db.store import get_setting, iso, transaction
from daytrade.notify.base import NotificationMessage, compute_silent


def enqueue(conn, msg: NotificationMessage, now: datetime, channel: str = "telegram") -> bool:
    now_s = iso(now)
    quiet = get_setting(conn, "notify.quiet_hours", "00:00-07:30@Asia/Taipei")
    silent = compute_silent(msg.market, msg.kind, now, quiet, requested=msg.silent)
    cur = conn.execute(
        "INSERT INTO notification_outbox (dedupe_key, kind, market, channel, payload_json, silent, status, attempts,"
        " created_at, updated_at) VALUES (?,?,?,?,?,?, 'pending', 0, ?, ?) ON CONFLICT(dedupe_key) DO NOTHING",
        (msg.dedupe_key, msg.kind, msg.market, channel, msg.to_json(), int(silent), now_s, now_s))
    return cur.rowcount == 1


def _progress(payload_json: str) -> int:
    try:
        return int(json.loads(payload_json).get("sent_parts", 0))
    except Exception:
        return 0


def dispatch(conn, notifier, now: datetime, dry_run: bool = False, keys: list[str] | None = None,
             out: Callable[[str], None] | None = None) -> list[dict]:
    """Send pending outbox rows. In dry-run nothing is sent and statuses are not changed."""
    rows = conn.execute("SELECT * FROM notification_outbox WHERE status='pending' ORDER BY created_at, dedupe_key"
                        ).fetchall()
    if keys is not None:
        rows = [r for r in rows if r["dedupe_key"] in set(keys)]
    quiet = get_setting(conn, "notify.quiet_hours", "00:00-07:30@Asia/Taipei")
    results = []
    for r in rows:
        msg = NotificationMessage.from_json(r["payload_json"])
        # silent is decided at SEND time (quiet hours depend on when it is sent); rule-based
        # True can never be turned into False by the caller
        silent = compute_silent(msg.market, msg.kind, now, quiet, requested=msg.silent)
        if dry_run:
            pv = notifier.preview(msg, silent)
            pv["silent"] = silent
            results.append({"dedupe_key": r["dedupe_key"], "dry_run": True, "preview": pv})
            if out:
                out(env.redact(json.dumps(pv, ensure_ascii=False, indent=2)))
            continue
        res = notifier.send(msg, silent, start_part=_progress(r["payload_json"]))
        now_s = iso(now)
        with transaction(conn):
            payload = json.loads(r["payload_json"])
            payload["sent_parts"] = res.sent_parts
            if res.ok:
                conn.execute(
                    "UPDATE notification_outbox SET status='sent', attempts=attempts+?, provider_message_id=?,"
                    " sent_at=?, silent=?, target_chat_id=?, message_thread_id=?, last_error=NULL, payload_json=?,"
                    " updated_at=? WHERE dedupe_key=? AND status='pending'",
                    (max(1, res.attempts), res.provider_message_id, now_s, int(silent),
                     getattr(notifier, "chat_id", None), getattr(notifier, "thread_id", None),
                     json.dumps(payload, ensure_ascii=False), now_s, r["dedupe_key"]))
            elif res.error_code in ("NOTIFY_THREAD_MISSING", "NOTIFY_CONFIG_MISSING"):
                conn.execute("UPDATE notification_outbox SET attempts=attempts+1, last_error=?, updated_at=?"
                             " WHERE dedupe_key=?", (res.error, now_s, r["dedupe_key"]))
                alerts.raise_alert(conn, now, msg.market if msg.market in ("TW", "US") else None, None,
                                   "critical", res.error_code, res.error or res.error_code,
                                   {"dedupe_key": r["dedupe_key"]}, key=r["dedupe_key"], push=False)
                alerts.local_log("notify_blocked", {"dedupe_key": r["dedupe_key"], "reason": res.error_code}, now)
            else:
                conn.execute(
                    "UPDATE notification_outbox SET status='failed', attempts=attempts+?, last_error=?,"
                    " payload_json=?, updated_at=? WHERE dedupe_key=?",
                    (max(1, res.attempts), res.error, json.dumps(payload, ensure_ascii=False), now_s, r["dedupe_key"]))
                alerts.raise_alert(conn, now, msg.market if msg.market in ("TW", "US") else None, None,
                                   "warning", "NOTIFY_FAILED",
                                   f"推播失敗（{r['dedupe_key']}）：{res.error}", {"dedupe_key": r["dedupe_key"]},
                                   key=r["dedupe_key"], push=False)
        results.append({"dedupe_key": r["dedupe_key"], "ok": res.ok, "error_code": res.error_code,
                        "error": res.error})
    return results


def retry_failed(conn, now: datetime) -> int:
    with transaction(conn):
        cur = conn.execute("UPDATE notification_outbox SET status='pending', updated_at=? WHERE status='failed'",
                           (iso(now),))
    return cur.rowcount
