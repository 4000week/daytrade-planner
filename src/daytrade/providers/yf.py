"""yfinance adapter (read-only market data). Timestamps normalised to bar START time
in the market's local timezone. Rate limited with exponential backoff."""
from __future__ import annotations

import time
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Callable

from daytrade import calendar as cal
from daytrade.money import D
from daytrade.providers.base import ProviderError
from daytrade.providers.ratelimit import RateLimiter
from daytrade.types import Bar, DailyBar

PRICE_Q = {"TW": Decimal("0.01"), "US": Decimal("0.0001")}


def yf_symbol(market: str, symbol: str) -> str:
    return f"{symbol}.TW" if market == "TW" else symbol


def _q(market: str, v) -> Decimal:
    return D(float(v)).quantize(PRICE_Q[market])


class YFinanceProvider:
    name = "yfinance"

    def __init__(self, yf_module=None, limiter: RateLimiter | None = None, max_attempts: int = 4,
                 backoff: float = 3.0, sleep: Callable[[float], None] = time.sleep,
                 raise_history_errors: bool = False):
        if yf_module is None:
            import yfinance as yf_module  # noqa: N813
        self.yf = yf_module
        self.limiter = limiter or RateLimiter(1.0)
        self.max_attempts = max_attempts
        self.backoff = backoff
        self.sleep = sleep
        self._history_options = {"raise_errors": True} if raise_history_errors else {}
        self._info: dict[str, dict] = {}

    def is_enabled(self) -> bool:
        return True

    def _call(self, fn):
        err = None
        for attempt in range(1, self.max_attempts + 1):
            self.limiter.wait()
            try:
                return fn()
            except Exception as exc:  # yfinance raises many types
                err = exc
                if attempt < self.max_attempts:
                    self.sleep(self.backoff * (2 ** (attempt - 1)))
        raise ProviderError(f"yfinance failed: {type(err).__name__}: {err}")

    def _history(self, ysym: str, **kw):
        return self._call(lambda: self.yf.Ticker(ysym).history(auto_adjust=False, actions=True,
                                                              **self._history_options, **kw))

    def intraday(self, market: str, symbol: str, d: str, interval: str = "1m", prepost: bool = False) -> list[Bar]:
        start = date.fromisoformat(d)
        df = self._history(yf_symbol(market, symbol), start=start.isoformat(),
                           end=(start + timedelta(days=1)).isoformat(), interval=interval, prepost=prepost)
        out = []
        if df is None or len(df) == 0:
            return out
        tz = cal.TZ[market]
        for ts, row in df.iterrows():
            dt = ts.to_pydatetime()
            dt = dt.replace(tzinfo=tz) if dt.tzinfo is None else dt.astimezone(tz)
            if dt.date() != start:
                continue
            try:
                o, h, l_, c = (_q(market, row[k]) for k in ("Open", "High", "Low", "Close"))
            except (ValueError, TypeError):
                continue
            v = row.get("Volume", 0)
            out.append(Bar(dt.replace(second=0, microsecond=0), o, h, l_, c, int(v) if v == v else 0))
        out.sort(key=lambda b: b.start)
        return out

    def daily(self, market: str, symbol: str, start: str, end_exclusive: str) -> list[DailyBar]:
        df = self._history(yf_symbol(market, symbol), start=start, end=end_exclusive, interval="1d")
        out = []
        if df is None or len(df) == 0:
            return out
        for ts, row in df.iterrows():
            d = ts.to_pydatetime().date().isoformat()
            try:
                o, h, l_, c = (_q(market, row[k]) for k in ("Open", "High", "Low", "Close"))
            except (ValueError, TypeError):
                continue
            v = row.get("Volume", 0)
            vol = int(v) if v == v else 0
            out.append(DailyBar(d, o, h, l_, c, vol, (c * vol).quantize(Decimal("1"))))
        return out

    def actions_on(self, market: str, symbol: str, d: str) -> bool:
        """True when trade date d is an ex-dividend or split date (known in advance)."""
        start = date.fromisoformat(d)
        df = self._history(yf_symbol(market, symbol), start=(start - timedelta(days=1)).isoformat(),
                           end=(start + timedelta(days=1)).isoformat(), interval="1d")
        if df is None or len(df) == 0:
            return False
        for ts, row in df.iterrows():
            if ts.to_pydatetime().date() == start:
                return bool((row.get("Dividends", 0) or 0) != 0 or (row.get("Stock Splits", 0) or 0) != 0)
        return False

    def info(self, symbol: str) -> dict:
        if symbol in self._info:
            return self._info[symbol]
        raw = self._call(lambda: self.yf.Ticker(symbol).info) or {}
        mc = raw.get("marketCap")
        info = {"market_cap": None if mc is None else Decimal(int(mc)), "sector": raw.get("sector"),
                "quote_type": raw.get("quoteType"), "name": raw.get("shortName") or raw.get("longName") or ""}
        self._info[symbol] = info
        return info

    def earnings_dates(self, symbol: str) -> list[datetime]:
        try:
            df = self._call(lambda: self.yf.Ticker(symbol).get_earnings_dates(limit=12))
        except ProviderError:
            return []
        if df is None or len(df) == 0:
            return []
        return [ts.to_pydatetime() for ts in df.index]

    def news(self, symbol: str) -> list[dict]:
        items = self._call(lambda: self.yf.Ticker(symbol).news) or []
        out = []
        for it in items:
            c = it.get("content") if isinstance(it, dict) and "content" in it else it
            title = (c or {}).get("title") or ""
            ts = (c or {}).get("pubDate") or (c or {}).get("providerPublishTime")
            when = None
            if isinstance(ts, (int, float)):
                when = datetime.fromtimestamp(ts, tz=cal.NEW_YORK)
            elif isinstance(ts, str):
                try:
                    when = datetime.fromisoformat(ts.replace("Z", "+00:00"))
                except ValueError:
                    when = None
            out.append({"title": title, "published": when})
        return out
