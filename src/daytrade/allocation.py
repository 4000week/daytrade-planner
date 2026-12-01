"""Capital allocation (spec 4.2, decision D1): w(N), B_i, R_t."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from daytrade.money import D, round_half_up


@dataclass(frozen=True)
class Allocation:
    n: int
    ratio: Decimal | None          # w(N); None when no trade
    ratio_str: str | None
    budget_x100: int               # per pick
    reserved_x100: int             # R_t = E - N*B
    trade: bool


def position_ratio(n: int, max_ratio: Decimal) -> Decimal:
    return min(Decimal(1) / Decimal(n), D(max_ratio))


def allocate(equity_open_x100: int, n: int, min_picks: int, max_ratio, currency: str) -> Allocation:
    """Budget floored to the currency minimum unit (TWD: 1 元 = 100 x100; USD: 0.01 = 1 x100)."""
    if n < min_picks or n <= 0:
        return Allocation(n, None, None, 0, equity_open_x100, False)
    unit = 100 if currency == "TWD" else 1
    max_ratio = D(max_ratio)
    if Decimal(1) / Decimal(n) <= max_ratio:
        budget = (equity_open_x100 // n) // unit * unit          # floor(E / N)
    else:
        budget = int((Decimal(equity_open_x100) * max_ratio) // 1) // unit * unit
    ratio = position_ratio(n, max_ratio)
    ratio_s = str(ratio.normalize()) if ratio == ratio.quantize(Decimal("0.1")) else str(round_half_up(ratio, 6))
    return Allocation(n, ratio, ratio_s, budget, equity_open_x100 - n * budget, True)
