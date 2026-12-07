"""Take-profit default is +2% for both markets; stop-loss and other rules stay unchanged."""
from decimal import Decimal as D

from conftest import session_bars

from daytrade import config as cfg
from daytrade import reconciler as rc
from daytrade.tw import orders as tw_orders
from daytrade.us import orders as us_orders

TW_DAY = "2026-12-02"
US_DAY = "2026-12-02"
TW_RULES = rc.MarketRules.from_params(cfg.default_params("TW"))
US_RULES = rc.MarketRules.from_params(cfg.default_params("US"))


def _off(o, h, l_, c):
    return rc.OfficialDaily(D(o), D(h), D(l_), D(c))


def test_default_target_multiplier_is_1_02_other_params_unchanged():
    tw, us = cfg.default_params("TW"), cfg.default_params("US")
    assert tw["tw"]["target_multiplier"] == "1.02"
    assert us["us"]["target_multiplier"] == "1.02"
    # entry, sizing, sessions, costs: unchanged
    assert tw["tw"]["buy_mode"] == "A" and tw["tw"]["buy_discount"] == "0.005"
    assert tw["tw"]["min_picks"] == 2 and tw["max_picks"] == 3 and tw["max_position_ratio"] == "0.5"
    assert tw["tw"]["session_open"] == "09:00" and tw["tw"]["sell_scan_end"] == "13:24"
    assert tw["tw"]["limit_pct"] == "0.10" and tw["tw"]["min_roundtrip_cost_rate"] == "0.0040"
    assert us["us"]["buy_multiplier"] == "0.998" and us["us"]["qty_buffer"] == "1.001"
    assert us["min_picks"] == 1 and us["max_picks"] == 3 and us["max_position_ratio"] == "0.5"
    assert us["us"]["session_open"] == "09:30" and us["us"]["lock_time"] == "09:20"
    assert us["us"]["min_roundtrip_cost_rate"] == "0.0015"
    assert "stop_loss" not in tw and "stop_loss" not in tw["tw"]
    assert "stop_loss" not in us and "stop_loss" not in us["us"]
    assert TW_RULES.target_multiplier == D("1.02") and US_RULES.target_multiplier == D("1.02")


def test_tw_take_profit_triggers_at_2pct_not_at_1_5pct():
    p = cfg.default_params("TW")
    o = tw_orders.build_order(D("100"), 50_000_000, p)
    assert o.buy_price == D("99.5") and o.target_price == D("101.5")
    order = rc.OrderSpec("TW", TW_DAY, o.buy_price, o.target_price, D("100"), o.target_capped, o.limit_down)
    # +1.5% from buy is 101.0, which would have crossed the old +1% target 100.5
    bars_15 = session_bars("TW", TW_DAY, "100", {
        10: ("100", "100", "99", "99.6"),
        20: ("100.4", "101.0", "100.4", "100.8"),
    })
    r15 = rc.reconcile(order, {"1m": bars_15}, _off("100", "101.0", "99", "100.2"), TW_RULES)
    assert r15.fill_status == rc.CLOSE_OUT
    assert r15.buy_price_exec == D("99.5") and r15.sell_price_exec == D("100.2")
    bars_20 = session_bars("TW", TW_DAY, "100", {
        10: ("100", "100", "99", "99.6"),
        20: ("100.4", "101.0", "100.4", "100.8"),
        30: ("101.4", "101.6", "101.4", "101.5"),
    })
    r20 = rc.reconcile(order, {"1m": bars_20}, _off("100", "101.6", "99", "101.5"), TW_RULES)
    assert r20.fill_status == rc.TAKE_PROFIT
    assert r20.sell_price_exec == D("101.5")
    assert r20.sell_time.startswith("2026-12-02T09:30")


def test_us_take_profit_triggers_at_2pct_not_at_1_5pct():
    p = cfg.default_params("US")
    assert us_orders.target_price(D("100.00"), p["us"]["target_multiplier"]) == D("102.00")
    order = rc.OrderSpec("US", US_DAY, D("100.00"), D("102.00"), D("99.00"))
    # high 101.50 is +1.5% and would have crossed the old +1% target 101.00
    bars_15 = session_bars("US", US_DAY, "100.2", {
        0: ("99.90", "100.2", "99.80", "100.1"),
        30: ("101.00", "101.50", "101.00", "101.20"),
    })
    r15 = rc.reconcile(order, {"1m": bars_15}, _off("99.90", "101.50", "99.80", "101.20"), US_RULES)
    assert r15.fill_status == rc.CLOSE_OUT
    assert r15.buy_price_exec == D("99.90") and r15.sell_price_exec == D("101.20")
    bars_20 = session_bars("US", US_DAY, "100.2", {
        0: ("99.90", "100.2", "99.80", "100.1"),
        30: ("101.00", "101.50", "101.00", "101.20"),
        60: ("101.80", "102.10", "101.80", "102.00"),
    })
    r20 = rc.reconcile(order, {"1m": bars_20}, _off("99.90", "102.10", "99.80", "102.00"), US_RULES)
    assert r20.fill_status == rc.TAKE_PROFIT
    assert r20.sell_price_exec == D("102.00")
    assert r20.sell_time.startswith("2026-12-02T10:30")


def test_no_intraday_stop_loss_deep_drawdown_still_closes_at_official_close():
    """No stop-loss: a large intra-day drop after the buy still exits at official close."""
    tw_order = rc.OrderSpec("TW", TW_DAY, D("99.5"), D("101.5"), D("100"), False, D("90"))
    tw_bars = session_bars("TW", TW_DAY, "100", {
        10: ("100", "100", "99", "99.6"),
        40: ("95", "96", "94", "95"),
    })
    r_tw = rc.reconcile(tw_order, {"1m": tw_bars}, _off("100", "100", "94", "95"), TW_RULES)
    assert r_tw.fill_status == rc.CLOSE_OUT and r_tw.sell_price_exec == D("95")
    us_order = rc.OrderSpec("US", US_DAY, D("100.00"), D("102.00"), D("99.00"))
    us_bars = session_bars("US", US_DAY, "100", {
        0: ("99.90", "100.2", "99.80", "100.1"),
        50: ("94", "95", "93", "94"),
    })
    r_us = rc.reconcile(us_order, {"1m": us_bars}, _off("99.90", "100.2", "93", "94"), US_RULES)
    assert r_us.fill_status == rc.CLOSE_OUT and r_us.sell_price_exec == D("94")
