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

    def get_json(self, url: str, params: dict | None = None, headers: dict | None = None):
        err = None
        h = {"User-Agent": USER_AGENT, "Accept": "application/json"}
        h.update(headers or {})
        self.last_status = None
        self.last_body = ""
        for attempt in range(1, self.max_attempts + 1):
            if self.limiter:
                self.limiter.wait()
            try:
                r = self.session.get(url, params=params, headers=h, timeout=self.timeout)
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
                self.sleep(self.backoff * (2 ** (attempt - 1)))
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
