import os
import socket
from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest

from daytrade import calendar as cal
from daytrade.types import Bar, DailyBar


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch, tmp_path):
    """Tests are fully offline and never see the real .env."""
    for k in list(os.environ):
        if k.startswith("DAYTRADE_"):
            monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("DAYTRADE_DISABLE_DOTENV", "1")
    monkeypatch.setenv("DAYTRADE_LOG_DIR", str(tmp_path / "logs"))

    def no_network(*a, **k):
        raise RuntimeError("network access is forbidden in tests")
    monkeypatch.setattr(socket.socket, "connect", no_network)
    monkeypatch.setattr(socket, "create_connection", no_network)
    cal.clear_overrides()
    yield
    cal.clear_overrides()


D = Decimal


def session_bars(market: str, d: str, base, overrides: dict | None = None, n: int | None = None,
                 interval: int = 1) -> list[Bar]:
    """Flat bars at `base`; overrides: index -> (o,h,l,c)."""
    tz = cal.TZ[market]
    start = datetime.combine(date.fromisoformat(d), datetime.min.time(), tzinfo=tz).replace(
        hour=9, minute=0 if market == "TW" else 30)
    if n is None:
        n = (270 if market == "TW" else 390) // interval
    out = []
    base = D(str(base))
    for i in range(n):
        o = h = l_ = c = base
        if overrides and i in overrides:
            o, h, l_, c = (D(str(x)) for x in overrides[i])
        out.append(Bar(start + timedelta(minutes=i * interval), o, h, l_, c, 1000))
    return out


def tw_history(close="100", vol_shares=10_000_000, rng="4.5", days=21, trade_date="2026-12-02",
               last_vol=None, closes=None) -> list[DailyBar]:
    """Daily history newest first passing all TW hard filters by default."""
    out = []
    d = date.fromisoformat(trade_date)
    for i in range(days):
        d = cal.prev_trading_day("TW", d)
        c = D(closes[i]) if closes and i < len(closes) else D(close)
        v = last_vol if (i == 0 and last_vol is not None) else vol_shares
        out.append(DailyBar(d.isoformat(), c, c + D(rng) / 2, c - D(rng) / 2, c, v, c * v))
    return out
