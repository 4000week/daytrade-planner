from decimal import Decimal as D

from daytrade import config as cfg
from daytrade import costs


def test_A14_tw_small_trade_min_fee_floor_tax_conservative():
    """A14: d=0.3, small amount -> fee min NT$20 each side, tax floored, conservative = max(rule, 0.40%)."""
    p = cfg.default_params("TW")
    c = costs.tw_costs(D("30.15"), D("30.45"), 1000, "2026-12-02", p)
    assert c.fee_buy == D("20") and c.fee_sell == D("20")        # 30150*0.0004275 = 12.9 -> min 20
    assert c.tax == D("45")                                       # floor(30450*0.0015 = 45.675)
    assert c.cost_rule == D("85")
    assert c.cost_conservative == D("120.60")                    # 30150 * 0.004 = 120.6 > 85


def test_tw_conservative_040_pct_main_ledger():
    p = cfg.default_params("TW")
    c = costs.tw_costs(D("248.5"), D("251"), 2000, "2026-12-02", p)
    assert c.fee_buy == D("212") and c.fee_sell == D("214")      # floor(497000*0.0004275)=212
    assert c.tax == D("753")                                      # floor(502000*0.0015)
    assert c.cost_rule == D("1179")
    assert c.cost_conservative == D("1988.00")                   # 497000 * 0.40%
    pnl = costs.trade_pnl(D("248.5"), D("251"), 2000, c)
    assert pnl.gross_x100 == 500_000 and pnl.net_x100 == 500_000 - 198_800
    assert pnl.net_rule_x100 == 500_000 - 117_900


def test_A15_us_costs_3bps_53bps_and_floor():
    """A15: TP 3 bps, close-out 53 bps of sell value; conservative = max(rule, 0.15% of buy)."""
    p = cfg.default_params("US")
    tp = costs.us_costs(D("100"), D("101"), 100, "TAKE_PROFIT", p)
    assert tp.cost_rule == D("0.30")                              # 10100 * 0.00003 = 0.303 -> 0.30
    assert tp.cost_conservative == D("15.00")                     # 10000 * 0.0015
    co = costs.us_costs(D("100"), D("99"), 100, "CLOSE_OUT", p)
    assert co.regulatory_fee + co.slippage == co.cost_rule
    assert co.cost_rule == D("5.25")                              # 9900*0.00053 = 5.247 (0.30+4.95)
    assert co.cost_conservative == D("15.00")
    big = costs.us_costs(D("10"), D("10"), 1000, "CLOSE_OUT", {**p, "us": {**p["us"], "min_roundtrip_cost_rate": "0.0001"}})
    assert big.cost_conservative == big.cost_rule


def test_us_cost_modes():
    p = cfg.default_params("US")
    p["us"]["cost_mode"] = "ibkr_pro"
    c = costs.us_costs(D("100"), D("101"), 100, "TAKE_PROFIT", p)
    assert c.fee_buy == D("1.00") and c.fee_sell == D("1.00")
    p["us"]["cost_mode"] = "flat"
    c = costs.us_costs(D("100"), D("101"), 100, "TAKE_PROFIT", p)
    assert c.cost_rule == D("6.03")


def test_A18_tw_tax_rate_expired_uses_normal_rate():
    """A18: after 2027-12-31 the day-trade tax rate reverts to 0.3% and is reported as expired."""
    p = cfg.default_params("TW")
    c = costs.tw_costs(D("100"), D("101"), 1000, "2028-01-03", p)
    assert c.tax == D("303") and c.tax_rate_expired
    c2 = costs.tw_costs(D("100"), D("101"), 1000, "2027-12-31", p)
    assert c2.tax == D("151") and not c2.tax_rate_expired


def test_A23_main_ledger_vs_rule_comparison():
    """A23: net_pnl uses conservative cost, net_pnl_rule uses detailed cost."""
    p = cfg.default_params("TW")
    c = costs.tw_costs(D("100"), D("101"), 3000, "2026-12-02", p)
    pnl = costs.trade_pnl(D("100"), D("101"), 3000, c)
    assert pnl.net_x100 == pnl.gross_x100 - int(c.cost_conservative * 100)
    assert pnl.net_rule_x100 == pnl.gross_x100 - int(c.cost_rule * 100)
    assert pnl.net_x100 < pnl.net_rule_x100
