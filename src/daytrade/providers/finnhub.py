"""Finnhub read-only adapter for quotes, company profiles, news and earnings.
Disabled without DAYTRADE_FINNHUB_API_KEY. Token is sent in a header, never in URLs."""
from __future__ import annotations

from datetime import datetime

from daytrade import calendar as cal
from daytrade import env
from daytrade.providers.base import HttpClient, ProviderDisabled
from daytrade.providers.ratelimit import PerMinuteLimiter

BASE = "https://finnhub.io/api/v1"


class FinnhubProvider:
    name = "finnhub"

    def __init__(self, api_key: str | None = None, http: HttpClient | None = None):
        self._key = api_key if api_key is not None else env.get("DAYTRADE_FINNHUB_API_KEY")
        self.http = http or HttpClient(limiter=PerMinuteLimiter(55))

    def is_enabled(self) -> bool:
        return bool(self._key)

    def status(self) -> str:
        return "已啟用" if self.is_enabled() else "未啟用（未設定 DAYTRADE_FINNHUB_API_KEY，改用備援資料源）"

    def _get(self, path: str, params: dict):
        if not self.is_enabled():
            raise ProviderDisabled("finnhub disabled")
        return self.http.get_json(f"{BASE}{path}", params, {"X-Finnhub-Token": self._key})

    def company_news(self, symbol: str, start: str, end: str) -> list[dict]:
        out = []
        for n in self._get("/company-news", {"symbol": symbol, "from": start, "to": end}) or []:
            ts = n.get("datetime")
            out.append({"title": n.get("headline") or "",
                        "published": datetime.fromtimestamp(ts, tz=cal.NEW_YORK) if ts else None})
        return out

    def quote(self, symbol: str) -> dict:
        """Latest quote: c (current), o, h, l, pc (previous close), t (unix time)."""
        return self._get("/quote", {"symbol": symbol}) or {}

    def profile2(self, symbol: str) -> dict:
        """Company profile: name, finnhubIndustry, marketCapitalization (USD millions), exchange, ..."""
        return self._get("/stock/profile2", {"symbol": symbol}) or {}

    def earnings(self, symbol: str, start: str, end: str) -> list[dict]:
        data = self._get("/calendar/earnings", {"symbol": symbol, "from": start, "to": end}) or {}
        return list(data.get("earningsCalendar") or [])
