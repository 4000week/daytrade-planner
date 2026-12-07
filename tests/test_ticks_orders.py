from decimal import Decimal as D

import pytest

from daytrade import config as cfg
from daytrade.allocation import allocate
from daytrade.tw import orders as tw_orders
from daytrade.tw.ticks import ceil_to_tick, floor_to_tick, is_valid_price, limit_down, limit_up, tick
from daytrade.us import orders as us_orders


@pytest.mark.parametrize("x,fl,ce", [
    ("9.99", "9.99", "9.99"), ("10", "10", "10"), ("10.03", "10.00", "10.05"),
    ("49.97", "49.95", "50.00"), ("50", "50", "50"), ("50.03", "50.0", "50.1"),
    ("99.95", "99.9", "100.0"), ("100", "100", "100"), ("100.3", "100.0", "100.5"),
    ("499.5", "499.5", "499.5"), ("499.7", "499.5", "500"), ("500", "500", "500"),
    ("500.5", "500", "501"), ("999", "999", "999"), ("999.5", "999", "1000"),
    ("1000", "1000", "1000"), ("1002", "1000", "1005"),
])
def test_A01_tick_boundaries(x, fl, ce):
    """A1: floor/ceil to tick at band edges give legal prices with the right direction."""
    f, c = floor_to_tick(D(x)), ceil_to_tick(D(x))
    assert f == D(fl) and c == D(ce)
    assert is_valid_price(f) and is_valid_price(c)
    assert f <= D(x) <= c


def test_A01_tick_table():
    assert tick(D("9.99")) == D("0.01") and tick(D("10")) == D("0.05")
    assert tick(D("50")) == D("0.1") and tick(D("100")) == D("0.5")
    assert tick(D("500")) == D("1") and tick(D("1000")) == D("5")


def test_tw_limit_prices():
    assert limit_up(D("100")) == D("110") and limit_down(D("100")) == D("90")
    assert limit_up(D("47.3")) == D("52.0")      # 52.03 -> floor tick 0.1
    assert limit_down(D("47.3")) == D("42.60")   # 42.57 -> ceil tick 0.05


def test_A02_target_capped_at_limit_up():
    """A2: target above limit-up is capped and flagged (TARGET_AT_LIMIT_UP)."""
    p = cfg.default_params("TW")
    p["tw"]["buy_mode"] = "B"
    p["tw"]["target_multiplier"] = "1.12"
    o = tw_orders.build_order(D("100"), 50_000_000, p)
    assert o.target_price == o.limit_up == D("110")
    assert o.target_capped


def test_tw_order_mode_a_and_lots():
    p = cfg.default_params("TW")
    o = tw_orders.build_order(D("250"), 50_000_000, p)   # budget NT$500,000
    assert o.buy_price == D("248.5")                       # floor_to_tick(248.75)
    assert o.target_price == D("253.5")                    # ceil_to_tick(248.5 * 1.02 = 253.47)
    assert o.lots == 2 and o.shares == 2000                # 500000 / (248500*1.0004275)


def test_A13_skipped_zero_qty_budget_not_redistributed():
    """A13: cannot afford 1 lot -> 0 lots (SKIPPED_ZERO_QTY); budget stays with that pick."""
    p = cfg.default_params("TW")
    a = allocate(100_000_000, 3, 2, "0.5", "TWD")
    o = tw_orders.build_order(D("2290"), a.budget_x100, p)
    assert o.lots == 0 and o.shares == 0
    other = tw_orders.build_order(D("100"), a.budget_x100, p)
    assert other.lots == 3  # unchanged budget, not inflated by the skipped one
    pu = cfg.default_params("US")
    assert us_orders.build_order(D("400"), 30_000, pu).shares == 0


def test_us_tick_half_up_and_ceil_target():
    """US: buy = round_half_up(P_pre*0.998, 2); target = ceil(P_buy*1.02, 2)."""
    assert us_orders.buy_price(D("120.00"), "0.998") == D("119.76")
    # 100.005 * 1 -> half-up to 100.01 (banker's would give 100.00)
    assert us_orders.buy_price(D("100.005"), "1") == D("100.01")
    assert us_orders.buy_price(D("100.0150"), "1") == D("100.02")
    assert us_orders.target_price(D("119.76"), "1.02") == D("122.16")  # 122.1552 -> ceil
    assert us_orders.target_price(D("100.00"), "1.02") == D("102.00")
    assert us_orders.target_price(D("100.01"), "1.02") == D("102.02")  # 102.0102 -> ceil
    o = us_orders.build_order(D("120.00"), 1_500_000, cfg.default_params("US"))
    assert o.buy_price == D("119.76") and o.target_price == D("122.16")


def test_A12a_us_single_pick_half_position():
    """A12a: US 1 pick, E=30,000 -> w=0.5, B=15,000.00, reserved 15,000.00."""
    a = allocate(3_000_000, 1, 1, "0.5", "USD")
    assert a.trade and a.ratio == D("0.5") and a.ratio_str == "0.5"
    assert a.budget_x100 == 1_500_000 and a.reserved_x100 == 1_500_000
    o = us_orders.build_order(D("120.00"), a.budget_x100, cfg.default_params("US"))
    assert o.shares == 125  # 15000 / (119.76*1.001) = 125.12


def test_A12c_two_picks_half_each():
    """A12c: 2 picks -> w=0.5 each, reserved cash only rounding residue."""
    a = allocate(3_000_001, 2, 1, "0.5", "USD")
    assert a.ratio_str == "0.5" and a.budget_x100 == 1_500_000 and a.reserved_x100 == 1
    t = allocate(100_000_150, 2, 2, "0.5", "TWD")
    assert t.budget_x100 == 50_000_000 and t.reserved_x100 == 150


def test_A12d_three_picks_third_each():
    """A12d: 3 picks -> w=1/3, B_i = floor(E/3)."""
    a = allocate(100_000_000, 3, 2, "0.5", "TWD")
    assert a.budget_x100 == 33_333_300  # floor(1,000,000/3)=333,333 元
    assert a.ratio_str == "0.333333"
    u = allocate(3_000_000, 3, 1, "0.5", "USD")
    assert u.budget_x100 == 1_000_000 and u.reserved_x100 == 0


def test_A12_tw_single_pick_is_no_trade_allocation():
    a = allocate(100_000_000, 1, 2, "0.5", "TWD")
    assert not a.trade and a.budget_x100 == 0
    assert not allocate(3_000_000, 0, 1, "0.5", "USD").trade  # A12b
