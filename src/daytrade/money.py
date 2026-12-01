"""Decimal helpers. Never use float for prices or money."""
from __future__ import annotations

import math
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP, Decimal, getcontext

getcontext().prec = 34

ZERO = Decimal("0")
ONE = Decimal("1")
HUNDRED = Decimal("100")


def D(x) -> Decimal:
    """Convert to Decimal without float artefacts."""
    if isinstance(x, Decimal):
        return x
    if isinstance(x, bool):
        raise TypeError("bool is not a number")
    if isinstance(x, int):
        return Decimal(x)
    if isinstance(x, float):
        if math.isnan(x) or math.isinf(x):
            raise ValueError("NaN/inf price")
        return Decimal(repr(x))
    s = str(x).strip().replace(",", "")
    return Decimal(s)


def round_half_up(x: Decimal, places: int) -> Decimal:
    q = Decimal(1).scaleb(-places)
    return D(x).quantize(q, rounding=ROUND_HALF_UP)


def floor_to(x: Decimal, unit: Decimal) -> Decimal:
    x, unit = D(x), D(unit)
    return (x / unit).to_integral_value(rounding=ROUND_FLOOR) * unit


def ceil_to(x: Decimal, unit: Decimal) -> Decimal:
    x, unit = D(x), D(unit)
    return (x / unit).to_integral_value(rounding=ROUND_CEILING) * unit


def floor_int(x: Decimal) -> int:
    return int(D(x).to_integral_value(rounding=ROUND_FLOOR))


def to_x100(amount: Decimal) -> int:
    """Amount (currency unit) -> integer of 0.01 units, half-up."""
    return int((D(amount) * HUNDRED).to_integral_value(rounding=ROUND_HALF_UP))


def from_x100(v: int) -> Decimal:
    return (Decimal(int(v)) / HUNDRED).quantize(Decimal("0.01"))


def ratio_str(x: Decimal | None, places: int = 6) -> str | None:
    if x is None:
        return None
    return str(round_half_up(x, places))


CURRENCY_PREFIX = {"TWD": "NT$", "USD": "US$"}
MARKET_CURRENCY = {"TW": "TWD", "US": "USD"}


def fmt_money(x100: int | None, currency: str, signed: bool = False) -> str:
    """Format x100 integer for humans. TWD shown to 1 元, USD to 0.01."""
    if x100 is None:
        return "—"
    v = from_x100(x100)
    prefix = CURRENCY_PREFIX[currency]
    places = 0 if currency == "TWD" else 2
    q = round_half_up(abs(v), places)
    body = f"{q:,.{places}f}"
    sign = ""
    if signed:
        if v > 0:
            sign = "+"
        elif v < 0 and q != 0:
            sign = "−"
    elif v < 0 and q != 0:
        sign = "−"
    return f"{sign}{prefix}{body}"


def fmt_pct(ratio: Decimal | str | None, places: int = 2, signed: bool = True) -> str:
    if ratio is None:
        return "—"
    r = D(ratio) * HUNDRED
    q = round_half_up(r, places)
    body = f"{abs(q):.{places}f}%"
    if q > 0 and signed:
        return "+" + body
    if q < 0:
        return "−" + body
    return body


def fmt_price(p: Decimal | str | None, market: str = "US") -> str:
    """US: 2 decimals. TW: decimals implied by tick size (250.0, 248.5, 49.95, 1500)."""
    if p is None:
        return "—"
    p = D(p)
    if market == "US":
        return f"{round_half_up(p, 2):.2f}"
    if p >= 500:
        places = 0 if p == p.to_integral_value() else 2
    elif p >= 50:
        places = 1
    else:
        places = 2
    if p != round_half_up(p, places):
        places = 2
    return f"{round_half_up(p, places):.{places}f}"
