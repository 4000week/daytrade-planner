"""US order prices and share sizing (spec 6.2, 6.3). Tick 0.01, half-up rounding."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from daytrade.money import D, ceil_to, floor_int, round_half_up, to_x100

CENT = Decimal("0.01")


@dataclass(frozen=True)
class UsOrder:
    ref_price: Decimal
    buy_price: Decimal
    target_price: Decimal
    shares: int
    est_cost_x100: int


def buy_price(p_pre, multiplier) -> Decimal:
    return round_half_up(D(p_pre) * D(multiplier), 2)


def target_price(p_buy, multiplier) -> Decimal:
    return ceil_to(D(p_buy) * D(multiplier), CENT)


def build_order(p_pre, budget_x100: int, params: dict) -> UsOrder:
    us = params["us"]
    b = buy_price(p_pre, us["buy_multiplier"])
    t = target_price(b, us["target_multiplier"])
    budget = Decimal(budget_x100) / 100
    q = max(0, floor_int(budget / (b * D(us["qty_buffer"]))))
    return UsOrder(D(p_pre), b, t, q, to_x100(b * q))
