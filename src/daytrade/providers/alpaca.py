"""Alpaca Market Data (read-only, https://data.alpaca.markets only). No trading endpoints.
Disabled without DAYTRADE_ALPACA_API_KEY / DAYTRADE_ALPACA_API_SECRET (legacy aliases
DAYTRADE_ALPACA_API_KEY_ID / DAYTRADE_ALPACA_API_SECRET_KEY are also accepted).
Free plan = IEX feed only: IEX volume is a small fraction of consolidated volume."""
from __future__ import annotations

from datetime import date, datetime, timedelta

from daytrade import calendar as cal
from daytrade import env
from daytrade.money import D
from daytrade.providers.base import HttpClient, ProviderDisabled
from daytrade.providers.ratelimit import PerMinuteLimiter
from daytrade.types import Bar, DailyBar

DATA_BASE = "https://data.alpaca.markets/v2"


class AlpacaDataProvider:
    name = "alpaca"

    def __init__(self, key_id: str | None = None, secret: str | None = None, http: HttpClient | None = None,
                 feed: str = "iex", *, first_page_only: bool = False):
        self._id = key_id if key_id is not None else env.get_first(*env.ALPACA_KEY_VARS)
        self._secret = secret if secret is not None else env.get_first(*env.ALPACA_SECRET_VARS)
        self.http = http or HttpClient(limiter=PerMinuteLimiter(150))
        self.feed = feed
        self._first_page_only = first_page_only

    def is_enabled(self) -> bool:
        return bool(self._id and self._secret)

    def status(self) -> str:
        return ("已啟用（IEX 免費資料，成交量會低估）" if self.is_enabled()
                else "未啟用（未設定 DAYTRADE_ALPACA_API_KEY／DAYTRADE_ALPACA_API_SECRET，改用備援資料源）")

    def _bars(self, symbol: str, timeframe: str, start: str, end: str) -> list[dict]:
        if not self.is_enabled():
            raise ProviderDisabled("alpaca disabled")
        headers = {"APCA-API-KEY-ID": self._id, "APCA-API-SECRET-KEY": self._secret}
        out, token = [], None
        while True:
            params = {"timeframe": timeframe, "start": start, "end": end, "feed": self.feed, "limit": 10000,
                      "adjustment": "raw"}
            if token:
                params["page_token"] = token
            data = self.http.get_json(f"{DATA_BASE}/stocks/{symbol}/bars", params, headers) or {}
            out += data.get("bars") or []
            token = data.get("next_page_token")
            if not token or self._first_page_only:
                return out

    def intraday(self, symbol: str, d: str, timeframe: str = "1Min") -> list[Bar]:
        s = datetime.combine(date.fromisoformat(d), datetime.min.time(), tzinfo=cal.NEW_YORK)
        rows = self._bars(symbol, timeframe, s.isoformat(), (s + timedelta(days=1)).isoformat())
        out = []
        for r in rows:
            dt = datetime.fromisoformat(r["t"].replace("Z", "+00:00")).astimezone(cal.NEW_YORK)
            out.append(Bar(dt, D(str(r["o"])), D(str(r["h"])), D(str(r["l"])), D(str(r["c"])), int(r.get("v", 0))))
        return out

    def daily(self, symbol: str, d: str) -> DailyBar | None:
        start = datetime.combine(date.fromisoformat(d), datetime.min.time(), tzinfo=cal.NEW_YORK)
        end = start + timedelta(days=1, seconds=-1)
        rows = self._bars(symbol, "1Day", start.isoformat(), end.isoformat())
        if not rows:
            return None
        r = rows[0]
        return DailyBar(d, D(str(r["o"])), D(str(r["h"])), D(str(r["l"])), D(str(r["c"])), int(r.get("v", 0)))
