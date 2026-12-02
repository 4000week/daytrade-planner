"""Alpaca Market Data (read-only, https://data.alpaca.markets only). No trading endpoints.
Disabled without DAYTRADE_ALPACA_API_KEY / DAYTRADE_ALPACA_API_SECRET (legacy aliases
DAYTRADE_ALPACA_API_KEY_ID / DAYTRADE_ALPACA_API_SECRET_KEY are also accepted).

Free plan feeds:
- ``iex``: real-time, but IEX is only a small fraction of consolidated volume.
- ``sip``: consolidated (full-market) volume, but only for queries whose ``end`` is at least
  15 minutes in the past (otherwise HTTP 403 "subscription does not permit querying recent
  SIP data"). ``end`` is therefore clamped to ``now - 16 min`` using a real UTC clock that is
  injectable for tests (deliberately NOT the job ``now_fn``, which may be a simulated time)."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Callable

from daytrade import calendar as cal
from daytrade import env
from daytrade.money import D
from daytrade.providers.base import HttpClient, ProviderDisabled, ProviderError, safe_error
from daytrade.providers.ratelimit import PerMinuteLimiter
from daytrade.types import Bar, DailyBar

DATA_BASE = "https://data.alpaca.markets/v2"
SIP_DELAY = timedelta(minutes=16)  # free plan: SIP end must be >= 15 minutes old; keep 1 minute margin
FEEDS = ("sip", "iex")


class SipUnavailable(ProviderError):
    """SIP feed refused (recent data not permitted by the subscription); caller falls back to IEX."""


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _floor_minute(dt: datetime) -> datetime:
    return dt.replace(second=0, microsecond=0)


class AlpacaDataProvider:
    name = "alpaca"

    def __init__(self, key_id: str | None = None, secret: str | None = None, http: HttpClient | None = None,
                 feed: str = "iex", *, first_page_only: bool = False,
                 clock: Callable[[], datetime] | None = None):
        self._id = key_id if key_id is not None else env.get_first(*env.ALPACA_KEY_VARS)
        self._secret = secret if secret is not None else env.get_first(*env.ALPACA_SECRET_VARS)
        self.http = http or HttpClient(limiter=PerMinuteLimiter(150))
        self.feed = feed
        self._first_page_only = first_page_only
        self.clock = clock or _utc_now

    def is_enabled(self) -> bool:
        return bool(self._id and self._secret)

    def status(self) -> str:
        return ("已啟用（SIP 延遲 15 分鐘＋IEX 即時；盤前量為下限）" if self.is_enabled()
                else "未啟用（未設定 DAYTRADE_ALPACA_API_KEY／DAYTRADE_ALPACA_API_SECRET，改用備援資料源）")

    def _bars(self, symbol: str, timeframe: str, start: str, end: str, feed: str | None = None) -> list[dict]:
        if not self.is_enabled():
            raise ProviderDisabled("alpaca disabled")
        feed = feed or self.feed
        if feed not in FEEDS:
            raise ValueError(f"unknown Alpaca feed: {feed}")
        headers = {"APCA-API-KEY-ID": self._id, "APCA-API-SECRET-KEY": self._secret}
        out, token = [], None
        while True:
            params = {"timeframe": timeframe, "start": start, "end": end, "feed": feed, "limit": 10000,
                      "adjustment": "raw"}
            if token:
                params["page_token"] = token
            try:
                data = self.http.get_json(f"{DATA_BASE}/stocks/{symbol}/bars", params, headers) or {}
            except ProviderError as exc:
                body = str(getattr(self.http, "last_body", "") or "").lower()
                if feed == "sip" and getattr(self.http, "last_status", None) == 403 and "recent sip" in body:
                    raise SipUnavailable(safe_error(f"alpaca SIP not permitted for recent data: {exc}",
                                                    headers)) from None
                raise
            out += data.get("bars") or []
            token = data.get("next_page_token")
            if not token or self._first_page_only:
                return out

    def sip_end(self, end: datetime) -> datetime:
        """Latest `end` the free plan allows for SIP: min(end, now_utc - 16 min), floored to the minute."""
        return _floor_minute(min(end, self.clock() - SIP_DELAY))

    def intraday_window(self, symbol: str, d: str, timeframe: str = "1Min", *, feed: str | None = None,
                        end: datetime | None = None) -> tuple[list[Bar], datetime]:
        """Bars of trade date `d` (ET) starting before the effective end; returns (bars, effective_end).
        Default end = 24:00 ET of `d`. For SIP the end is clamped to now-16min; only bars starting
        strictly before the effective end are kept, so every returned minute is complete."""
        feed = feed or self.feed
        s = datetime.combine(date.fromisoformat(d), datetime.min.time(), tzinfo=cal.NEW_YORK)
        e = end if end is not None else s + timedelta(days=1)
        if e.tzinfo is None:
            raise ValueError("end must be tz-aware")
        if feed == "sip":
            e = self.sip_end(e)
        e = e.astimezone(cal.NEW_YORK)
        if e <= s:
            if not self.is_enabled():
                raise ProviderDisabled("alpaca disabled")
            return [], s  # nothing old enough to query yet
        rows = self._bars(symbol, timeframe, s.isoformat(), e.isoformat(), feed)
        out = []
        for r in rows:
            dt = datetime.fromisoformat(r["t"].replace("Z", "+00:00")).astimezone(cal.NEW_YORK)
            if dt < e:
                out.append(Bar(dt, D(str(r["o"])), D(str(r["h"])), D(str(r["l"])), D(str(r["c"])),
                               int(r.get("v", 0))))
        return out, e

    def intraday(self, symbol: str, d: str, timeframe: str = "1Min", *, feed: str | None = None,
                 end: datetime | None = None) -> list[Bar]:
        return self.intraday_window(symbol, d, timeframe, feed=feed, end=end)[0]

    def daily(self, symbol: str, d: str) -> DailyBar | None:
        start = datetime.combine(date.fromisoformat(d), datetime.min.time(), tzinfo=cal.NEW_YORK)
        end = start + timedelta(days=1, seconds=-1)
        rows = self._bars(symbol, "1Day", start.isoformat(), end.isoformat())
        if not rows:
            return None
        r = rows[0]
        return DailyBar(d, D(str(r["o"])), D(str(r["h"])), D(str(r["l"])), D(str(r["c"])), int(r.get("v", 0)))
