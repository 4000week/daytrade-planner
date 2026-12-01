"""TWSE tick sizes, rounding to ticks and daily price limits (spec 5.2, 5.3)."""
from __future__ import annotations

from decimal import Decimal

from daytrade.money import D, ceil_to, floor_to

_TICKS = (
    (Decimal("10"), Decimal("0.01")),
    (Decimal("50"), Decimal("0.05")),
    (Decimal("100"), Decimal("0.1")),
    (Decimal("500"), Decimal("0.5")),
    (Decimal("1000"), Decimal("1")),
)


def tick(p) -> Decimal:
    p = D(p)
    for upper, t in _TICKS:
        if p < upper:
            return t
    return Decimal("5")


def is_valid_price(p) -> bool:
    p = D(p)
    return p > 0 and (p % tick(p)) == 0


def floor_to_tick(x) -> Decimal:
    x = D(x)
    r = floor_to(x, tick(x))
    # Flooring never crosses into a lower band with a coarser tick, but guard anyway.
    if not is_valid_price(r):
        r = floor_to(r, tick(r))
    return r


def ceil_to_tick(x) -> Decimal:
    x = D(x)
    r = ceil_to(x, tick(x))
    # e.g. 49.97 -> 50.00 is valid (lower edge of next band) and used as is.
    if not is_valid_price(r):
        r = ceil_to(r, tick(r))
    return r


def limit_up(p_ref, pct: Decimal = Decimal("0.10")) -> Decimal:
    return floor_to_tick(D(p_ref) * (1 + pct))


def limit_down(p_ref, pct: Decimal = Decimal("0.10")) -> Decimal:
    return ceil_to_tick(D(p_ref) * (1 - pct))
