"""Provider base: HTTP client with timeout, retry/backoff, rate limit and redaction;
look-ahead guard helpers."""
from __future__ import annotations

import logging
import re
import time
from datetime import datetime
from typing import Callable, Iterable

import requests

from daytrade import env
from daytrade.providers.ratelimit import RateLimiter
from daytrade.types import Bar, DailyBar

log = logging.getLogger("daytrade.providers")

USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) daytrade-paper-sim/0.1"


class ProviderError(RuntimeError):
    pass


class ProviderDisabled(ProviderError):
    pass


class Deadline:
    """Overall time budget for a group of fetches (spec 5.1.1). `clock` is monotonic seconds
    and injectable; nothing may start an attempt or a sleep that would end after `end`."""

    def __init__(self, seconds: float, clock: Callable[[], float] = time.monotonic):
        self.clock = clock
        self.seconds = max(0.0, float(seconds))
        self.end = clock() + self.seconds
        self.reason = ""   # human-readable cause shown in alerts when this budget runs out

    def remaining(self) -> float:
        return self.end - self.clock()

    def expired(self) -> bool:
        return self.remaining() <= 0


class DeadlineExceeded(ProviderError):
    pass


class HttpClient:
    def __init__(self, limiter: RateLimiter | None = None, session: requests.Session | None = None,
                 timeout: float = 30.0, max_attempts: int = 4, backoff: float = 3.0,
                 sleep: Callable[[float], None] = time.sleep):
        self.limiter = limiter
        self.session = session or requests.Session()
        self.timeout = timeout
        self.max_attempts = max_attempts
        self.backoff = backoff
        self.sleep = sleep
        self.deadline: Deadline | None = None   # set by the caller for a bounded batch of fetches

    def get_json(self, url: str, params: dict | None = None, headers: dict | None = None):
        err = None
        h = {"User-Agent": USER_AGENT, "Accept": "application/json"}
        h.update(headers or {})
        self.last_status = None
        self.last_body = ""
        for attempt in range(1, self.max_attempts + 1):
            dl = self.deadline
            if dl is not None:
                delay = self.limiter.next_delay() if self.limiter else 0.0
                if dl.remaining() <= delay:
                    raise DeadlineExceeded(safe_error(f"GET {url.split('?')[0]} skipped: time budget used up", headers))
            if self.limiter:
                self.limiter.wait()
            timeout = self.timeout
            if dl is not None:
                timeout = min(timeout, dl.remaining())   # per-request timeout never outlives the budget
                if timeout <= 0:
                    raise DeadlineExceeded(safe_error(f"GET {url.split('?')[0]} skipped: time budget used up", headers))
            try:
                r = self.session.get(url, params=params, headers=h, timeout=timeout)
                self.last_status = r.status_code
                if r.status_code == 200 and r.content.strip():
                    return r.json()
                err = f"HTTP {r.status_code}, {len(r.content)} bytes"
                # short, redacted body excerpt kept only for error classification (e.g. SIP 403)
                self.last_body = safe_error(r.content[:300].decode("utf-8", "replace"), headers)
                if 400 <= r.status_code < 500 and r.status_code not in (408, 429):
                    break
            except (requests.RequestException, ValueError) as exc:
                err = f"{type(exc).__name__}: {exc}"
            if attempt < self.max_attempts:
                pause = self.backoff * (2 ** (attempt - 1))
                if dl is not None and dl.remaining() <= pause:
                    break   # a sleep that would end after the deadline: give up now
                self.sleep(pause)
        raise ProviderError(safe_error(f"GET {url.split('?')[0]} failed: {err}", headers))


_QUERY = re.compile(r"\?[^\s'\"<>)]*")


def safe_error(text: str, headers: dict | None = None) -> str:
    """Remove query strings (may carry parameters) and redact any secret / header value."""
    extra = [str(v) for v in (headers or {}).values() if v and len(str(v)) >= 6]
    return env.redact(_QUERY.sub("?…", str(text)), extra)


def bars_before(bars: Iterable[Bar], cutoff: datetime) -> list[Bar]:
    """Look-ahead guard: only bars that have fully ENDED... conservatively, bars that START before cutoff."""
    if cutoff.tzinfo is None:
        raise ValueError("cutoff must be tz-aware")
    return [b for b in bars if b.start < cutoff]


def daily_before(bars: Iterable[DailyBar], trade_date: str) -> list[DailyBar]:
    """Look-ahead guard for daily data: strictly dates < trade_date, newest first."""
    return sorted([b for b in bars if b.date < trade_date], key=lambda b: b.date, reverse=True)
