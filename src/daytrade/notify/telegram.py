"""Telegram notifier (spec 10.5). Always sends to the configured forum topic
(message_thread_id). Refuses to send when chat/thread/token is missing.
The bot token never appears in payloads, logs, errors or outputs."""
from __future__ import annotations

import time
from typing import Callable

import requests

from daytrade import env
from daytrade.notify.base import DeliveryResult, NotificationMessage
from daytrade.notify.formatter import render_html_lines, split_lines

API_BASE = "https://api.telegram.org"
PERMANENT_MARKERS = ("message thread not found", "topic_closed", "topic_deleted", "chat not found",
                     "not enough rights", "bot was kicked", "forbidden", "have no rights")
MASK_SET = "<已設定（遮蔽）>"
MASK_UNSET = "<未設定>"


class TelegramNotifier:
    name = "telegram"

    def __init__(self, token: str | None, chat_id: str | None, thread_id: str | int | None,
                 session: requests.Session | None = None, sleep: Callable[[float], None] = time.sleep,
                 max_attempts: int = 5, base_delay: float = 1.0, timeout: float = 20.0):
        self._token = token or None
        self.chat_id = (str(chat_id).strip() or None) if chat_id is not None else None
        tid = str(thread_id).strip() if thread_id is not None else ""
        self.thread_id: int | None = int(tid) if tid.lstrip("-").isdigit() else None
        self._session = session
        self._sleep = sleep
        self.max_attempts = max_attempts
        self.base_delay = base_delay
        self.timeout = timeout

    @classmethod
    def from_env(cls, **kw) -> "TelegramNotifier":
        return cls(env.get("DAYTRADE_TELEGRAM_BOT_TOKEN"), env.get("DAYTRADE_TELEGRAM_CHAT_ID"),
                   env.get("DAYTRADE_TELEGRAM_THREAD_ID"), **kw)

    # -------------------------------------------------------------- helpers
    def config_problem(self) -> str | None:
        if self.thread_id is None:
            return "NOTIFY_THREAD_MISSING"
        if not self.chat_id or not self._token:
            return "NOTIFY_CONFIG_MISSING"
        return None

    def build_payloads(self, message: NotificationMessage, silent: bool) -> list[dict]:
        """Payloads exactly as they would be POSTed (token is in the URL only, never here)."""
        segments = split_lines(render_html_lines(message))
        return [{
            "chat_id": self.chat_id,
            "message_thread_id": self.thread_id,
            "text": seg,
            "parse_mode": "HTML",
            "disable_notification": bool(silent),
            "link_preview_options": {"is_disabled": True},
        } for seg in segments]

    def preview(self, message: NotificationMessage, silent: bool) -> dict:
        problem = self.config_problem()
        payloads = self.build_payloads(message, silent)
        for p in payloads:
            p["chat_id"] = MASK_SET if self.chat_id else MASK_UNSET
            p["message_thread_id"] = MASK_SET if self.thread_id is not None else MASK_UNSET
        return {
            "channel": "telegram",
            "dedupe_key": message.dedupe_key,
            "would_send": problem is None,
            "blocked_reason": problem,
            "blocked_message": _blocked_text(problem),
            "token": MASK_SET if self._token else MASK_UNSET,
            "payloads": payloads,
        }

    def _session_obj(self) -> requests.Session:
        if self._session is None:
            self._session = requests.Session()
        return self._session

    # -------------------------------------------------------------- send
    def send(self, message: NotificationMessage, silent: bool, start_part: int = 0) -> DeliveryResult:
        problem = self.config_problem()
        if problem:
            return DeliveryResult(ok=False, error=_blocked_text(problem), retryable=False, error_code=problem)
        payloads = self.build_payloads(message, silent)
        url = f"{API_BASE}/bot{self._token}/sendMessage"
        sent = start_part
        last_id = None
        total_attempts = 0
        for idx in range(start_part, len(payloads)):
            ok, mid, err, permanent, attempts = self._post_with_retry(url, payloads[idx])
            total_attempts += attempts
            if not ok:
                return DeliveryResult(ok=False, error=err, retryable=not permanent,
                                      error_code="NOTIFY_FAILED", sent_parts=sent, attempts=total_attempts)
            sent += 1
            last_id = mid
        return DeliveryResult(ok=True, provider_message_id=None if last_id is None else str(last_id),
                              sent_parts=sent, attempts=total_attempts)

    def _post_with_retry(self, url: str, payload: dict):
        err = None
        for attempt in range(1, self.max_attempts + 1):
            delay = self.base_delay * (2 ** (attempt - 1))
            try:
                resp = self._session_obj().post(url, json=payload, timeout=self.timeout)
                status = resp.status_code
                try:
                    data = resp.json()
                except Exception:
                    data = {}
                if status == 200 and data.get("ok"):
                    return True, (data.get("result") or {}).get("message_id"), None, False, attempt
                desc = str(data.get("description") or f"HTTP {status}")
                err = self._redact(f"HTTP {status}: {desc}")
                low = desc.lower()
                if status in (400, 403) and (status == 403 or any(m in low for m in PERMANENT_MARKERS)):
                    return False, None, err, True, attempt
                if status == 429:
                    ra = (data.get("parameters") or {}).get("retry_after")
                    if ra:
                        delay = max(delay, float(ra))
                elif 400 <= status < 500:
                    return False, None, err, True, attempt
            except requests.RequestException as exc:
                err = self._redact(f"{type(exc).__name__}: {exc}")
            if attempt < self.max_attempts:
                self._sleep(delay)
        return False, None, err, False, self.max_attempts

    def _redact(self, s: str) -> str:
        s = env.redact(s, [self._token] if self._token else [])
        return s


def _blocked_text(problem: str | None) -> str | None:
    if problem == "NOTIFY_THREAD_MISSING":
        return "未設定 DAYTRADE_TELEGRAM_THREAD_ID（專屬主題），拒絕送出，不會改發到群組主頻道。"
    if problem == "NOTIFY_CONFIG_MISSING":
        return "未設定 DAYTRADE_TELEGRAM_BOT_TOKEN 或 DAYTRADE_TELEGRAM_CHAT_ID，拒絕送出。"
    return None
