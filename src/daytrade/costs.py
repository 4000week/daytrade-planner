"""Transaction cost model (spec chapter 8). Detailed (rule) and conservative cost."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from daytrade.money import D, floor_to, round_half_up, to_x100


@dataclass(frozen=True)
class CostBreakdown:
    buy_value: Decimal
    sell_value: Decimal
    fee_buy: Decimal
    fee_sell: Decimal
    tax: Decimal
    regulatory_fee: Decimal
    slippage: Decimal
    cost_rule: Decimal
    cost_conservative: Decimal
    tax_rate_expired: bool = False

    def x100(self) -> dict:
        return {k: to_x100(getattr(self, k)) for k in (
            "buy_value", "sell_value", "fee_buy", "fee_sell", "tax", "regulatory_fee", "slippage",
            "cost_rule", "cost_conservative")}


def tw_tax_rate(trade_date: str, params: dict) -> tuple[Decimal, bool]:
    tw = params["tw"]
    if date.fromisoformat(trade_date) > date.fromisoformat(tw["daytrade_tax_until"]):
        return D(tw["normal_tax_rate"]), True
    return D(tw["daytrade_tax_rate"]), False


def tw_costs(buy_exec, sell_exec, shares: int, trade_date: str, params: dict) -> CostBreakdown:
    tw = params["tw"]
    v_buy = D(buy_exec) * shares
    v_sell = D(sell_exec) * shares
    rate = D(tw["fee_rate"]) * D(tw["fee_discount"])
    fee_min = D(tw["fee_min"])
    fee_buy = max(fee_min, floor_to(v_buy * rate, Decimal(1)))
    fee_sell = max(fee_min, floor_to(v_sell * rate, Decimal(1)))
    tax_rate, expired = tw_tax_rate(trade_date, params)
    tax = floor_to(v_sell * tax_rate, Decimal(1))
    rule = fee_buy + fee_sell + tax
    cons = max(rule, round_half_up(v_buy * D(tw["min_roundtrip_cost_rate"]), 2))
    return CostBreakdown(v_buy, v_sell, fee_buy, fee_sell, tax, Decimal(0), Decimal(0), rule, cons, expired)


def us_costs(buy_exec, sell_exec, shares: int, fill_status: str, params: dict) -> CostBreakdown:
    us = params["us"]
    v_buy = D(buy_exec) * shares
    v_sell = D(sell_exec) * shares
    mode = us["cost_mode"]
    reg = round_half_up(v_sell * D(us["reg_fee_rate"]), 2)
    slip = round_half_up(v_sell * D(us["moc_slippage_rate"]), 2) if fill_status == "CLOSE_OUT" else Decimal(0)
    fee_buy = fee_sell = Decimal(0)
    if mode == "flat":
        rule = round_half_up((v_buy + v_sell) * D(us["flat_rate"]), 2)
        reg = slip = Decimal(0)
    else:
        if mode == "ibkr_pro":
            per = D(us["ibkr_per_share"]) * shares
            fee_buy = fee_sell = max(D(us["ibkr_min"]), round_half_up(per, 2))
        rule = fee_buy + fee_sell + reg + slip
    cons = max(rule, round_half_up(v_buy * D(us["min_roundtrip_cost_rate"]), 2))
    return CostBreakdown(v_buy, v_sell, fee_buy, fee_sell, Decimal(0), reg, slip, rule, cons)


def compute_costs(market: str, buy_exec, sell_exec, shares: int, fill_status: str, trade_date: str,
                  params: dict) -> CostBreakdown:
    if market == "TW":
        return tw_costs(buy_exec, sell_exec, shares, trade_date, params)
    return us_costs(buy_exec, sell_exec, shares, fill_status, params)


@dataclass(frozen=True)
class TradePnl:
    gross_x100: int
    net_x100: int
    net_rule_x100: int
    net_return_pct: Decimal


def trade_pnl(buy_exec, sell_exec, shares: int, costs: CostBreakdown) -> TradePnl:
    gross = (D(sell_exec) - D(buy_exec)) * shares
    gross_x100 = to_x100(gross)
    cons_x100 = to_x100(costs.cost_conservative)
    rule_x100 = to_x100(costs.cost_rule)
    net_x100 = gross_x100 - cons_x100
    ret = Decimal(net_x100) / Decimal(to_x100(costs.buy_value)) if costs.buy_value else Decimal(0)
    return TradePnl(gross_x100, net_x100, gross_x100 - rule_x100, round_half_up(ret, 6))
