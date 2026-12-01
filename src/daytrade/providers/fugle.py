"""Fugle MarketData (read-only) adapter. Disabled without DAYTRADE_FUGLE_API_KEY."""
from __future__ import annotations

from datetime import datetime

from daytrade import calendar as cal
from daytrade import env
from daytrade.money import D
from daytrade.providers.base import HttpClient, ProviderDisabled
from daytrade.providers.ratelimit import PerMinuteLimiter
from daytrade.types import Bar

BASE = "https://api.fugle.tw/marketdata/v1.0/stock"


class FugleProvider:
    name = "fugle"

    def __init__(self, api_key: str | None = None, http: HttpClient | None = None):
        self._key = api_key if api_key is not None else env.get("DAYTRADE_FUGLE_API_KEY")
        self.http = http or HttpClient(limiter=PerMinuteLimiter(50))

    def is_enabled(self) -> bool:
        return bool(self._key)

    def status(self) -> str:
        return "已啟用" if self.is_enabled() else "未啟用（未設定 DAYTRADE_FUGLE_API_KEY，改用備援資料源）"

    def _headers(self) -> dict:
        if not self.is_enabled():
            raise ProviderDisabled("fugle disabled")
        return {"X-API-KEY": self._key}

    def intraday_candles(self, symbol: str, timeframe: str = "1") -> list[Bar]:
        """MarketData v1.0 REST: GET /stock/intraday/candles/{symbol} (today's session only)."""
        data = self.http.get_json(f"{BASE}/intraday/candles/{symbol}", {"timeframe": timeframe}, self._headers())
        return self._parse(data)

    def historical_candles(self, symbol: str, d_from: str, d_to: str | None = None,
                           timeframe: str = "1") -> list[Bar]:
        """MarketData v1.0 REST: GET /stock/historical/candles/{symbol}?from&to&timeframe."""
        data = self.http.get_json(f"{BASE}/historical/candles/{symbol}",
                                  {"from": d_from, "to": d_to or d_from, "timeframe": timeframe}, self._headers())
        return self._parse(data)

    def candles(self, symbol: str, d: str, timeframe: str = "1", today: str | None = None) -> list[Bar]:
        if today is not None and d == today:
            bars = self.intraday_candles(symbol, timeframe)
        else:
            bars = self.historical_candles(symbol, d, d, timeframe)
        return [b for b in bars if b.start.date().isoformat() == d]

    @staticmethod
    def _parse(data) -> list[Bar]:
        out = []
        for c in (data or {}).get("data", []):
            raw = str(c["date"])
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            dt = dt.replace(tzinfo=cal.TAIPEI) if dt.tzinfo is None else dt.astimezone(cal.TAIPEI)
            out.append(Bar(dt, D(str(c["open"])), D(str(c["high"])), D(str(c["low"])), D(str(c["close"])),
                           int(c.get("volume") or 0)))
        out.sort(key=lambda b: b.start)
        return out
