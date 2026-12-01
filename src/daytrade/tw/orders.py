"""TW order prices and lot sizing (spec 5.4, 5.5)."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from daytrade.money import D, floor_int, to_x100
from daytrade.tw.ticks import ceil_to_tick, floor_to_tick, limit_down, limit_up


@dataclass(frozen=True)
class TwOrder:
    ref_price: Decimal
    buy_price: Decimal
    target_price: Decimal
    limit_up: Decimal
    limit_down: Decimal
    target_capped: bool
    lots: int
    shares: int
    est_cost_x100: int


def build_order(p_ref, budget_x100: int, params: dict) -> TwOrder:
    tw = params["tw"]
    p_ref = D(p_ref)
    up, down = limit_up(p_ref, D(tw["limit_pct"])), limit_down(p_ref, D(tw["limit_pct"]))
    if tw["buy_mode"] == "B":
        buy = p_ref
    else:
        buy = floor_to_tick(p_ref * (1 - D(tw["buy_discount"])))
    raw_target = ceil_to_tick(buy * D(tw["target_multiplier"]))
    capped = raw_target >= up
    target = min(raw_target, up)
    r_fee = D(tw["fee_rate"]) * D(tw["fee_discount"])
    lot = int(tw["lot_size"])
    per_lot = buy * lot * (1 + r_fee)
    budget = Decimal(budget_x100) / 100
    lots = max(0, floor_int(budget / per_lot))
    est = to_x100(buy * lot * lots)
    return TwOrder(p_ref, buy, target, up, down, capped, lots, lots * lot, est)
