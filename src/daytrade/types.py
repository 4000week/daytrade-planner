"""Core value types shared across modules (all prices are Decimal)."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal


@dataclass(frozen=True)
class Bar:
    """Intraday bar; `start` is the bar START time, tz-aware, market local tz."""
    start: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: int = 0

    def to_json(self) -> dict:
        return {"t": self.start.isoformat(), "o": str(self.open), "h": str(self.high),
                "l": str(self.low), "c": str(self.close), "v": int(self.volume)}

    @staticmethod
    def from_json(d: dict) -> "Bar":
        return Bar(datetime.fromisoformat(d["t"]), Decimal(d["o"]), Decimal(d["h"]),
                   Decimal(d["l"]), Decimal(d["c"]), int(d.get("v", 0)))


@dataclass(frozen=True)
class DailyBar:
    date: str  # YYYY-MM-DD (market local)
    open: Decimal | None
    high: Decimal | None
    low: Decimal | None
    close: Decimal | None
    volume: int | None = None  # shares
    value: Decimal | None = None  # traded value in currency
    halted: bool = False

    def to_json(self) -> dict:
        f = lambda x: None if x is None else str(x)  # noqa: E731
        return {"date": self.date, "o": f(self.open), "h": f(self.high), "l": f(self.low),
                "c": f(self.close), "v": self.volume, "value": f(self.value), "halted": self.halted}

    @staticmethod
    def from_json(d: dict) -> "DailyBar":
        g = lambda k: None if d.get(k) in (None, "") else Decimal(d[k])  # noqa: E731
        return DailyBar(d["date"], g("o"), g("h"), g("l"), g("c"), d.get("v"), g("value"),
                        bool(d.get("halted", False)))


@dataclass(frozen=True)
class TwVolumeReference:
    """TWSE official volume reference for one TW symbol and day, in SHARES.

    raw:     MI_INDEX 成交股數 as published (the first version right after the close holds
             regular trading only; the later complete version also includes block trades,
             after-hours fixed-price trades and odd lots).
    regular: raw minus block (BFIAUU), after-hours fixed price (BFT41U, lots x 1000),
             intraday odd lot (TWTC7U) and after-hours odd lot (TWT53U); None unless all
             four datasets were published.
    parts:   the four deductions in shares (None = dataset not yet published)."""
    raw: int | None
    regular: int | None
    parts: dict = field(default_factory=dict)

    def available(self) -> bool:
        return self.raw is not None or self.regular is not None

    def to_json(self) -> dict:
        return {"raw": self.raw, "regular": self.regular, "parts": dict(self.parts)}


@dataclass
class Alert:
    severity: str  # info | warning | critical
    code: str
    message: str
    context: dict = field(default_factory=dict)
