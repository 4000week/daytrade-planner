from decimal import Decimal as D

from conftest import session_bars

from daytrade import config as cfg
from daytrade import reconciler as rc

TW_DAY = "2026-12-02"
US_DAY = "2026-12-02"
TW_RULES = rc.MarketRules.from_params(cfg.default_params("TW"))
US_RULES = rc.MarketRules.from_params(cfg.default_params("US"))


def tw_order(buy="99.5", target="100.5", prev="100", capped=False, down="90"):
    return rc.OrderSpec("TW", TW_DAY, D(buy), D(target), D(prev), capped, D(down))


def us_order(buy="100.00", target="101.00", prev="99.00"):
    return rc.OrderSpec("US", US_DAY, D(buy), D(target), D(prev))


def off(o, h, l_, c):
    return rc.OfficialDaily(D(o), D(h), D(l_), D(c))


def test_A03_tw_open_at_or_below_buy_fills_at_open_sell_from_0901():
    """A3: official open <= buy -> fill at open price; sell checked from 09:01 (not the 09:00 bar)."""
    bars = session_bars("TW", TW_DAY, "99.6", {0: ("99.4", "101", "99.4", "100"), 5: ("100", "101", "100", "100.5")})
    r = rc.reconcile(tw_order(), {"1m": bars}, off("99.4", "101", "99.4", "100"), TW_RULES)
    assert r.fill_status == rc.TAKE_PROFIT
    assert r.buy_price_exec == D("99.4") and r.buy_time.endswith("09:00:00+08:00")
    assert r.sell_time.startswith("2026-12-02T09:05")  # 09:00 bar's high 101 was NOT used
    assert r.bar_source == "1m"


def test_A04_low_equal_buy_is_not_a_fill():
    """A4: L == buy price does not fill (strict penetration)."""
    bars = session_bars("TW", TW_DAY, "100", {10: ("100", "100", "99.5", "100")})
    r = rc.reconcile(tw_order(), {"1m": bars}, off("100", "100", "99.5", "100"), TW_RULES)
    assert r.fill_status == rc.NO_FILL
    assert r.counterfactual["cf_gap_pct"] == D("0")


def test_A05_same_bar_no_buy_and_sell():
    """A5: one bar crossing both buy and target -> only the buy is recognised; sell from next bar."""
    bars = session_bars("TW", TW_DAY, "100", {10: ("100", "101", "99", "100")})
    r = rc.reconcile(tw_order(), {"1m": bars}, off("100", "101", "99", "100"), TW_RULES)
    assert r.fill_status == rc.CLOSE_OUT
    assert r.buy_time.startswith("2026-12-02T09:10")
    bars2 = session_bars("TW", TW_DAY, "100", {10: ("100", "101", "99", "100"), 11: ("100", "100.6", "100", "100")})
    r2 = rc.reconcile(tw_order(), {"1m": bars2}, off("100", "101", "99", "100"), TW_RULES)
    assert r2.fill_status == rc.TAKE_PROFIT and r2.sell_time.startswith("2026-12-02T09:11")
    assert r2.sell_price_exec == D("100.5") and r2.bars_to_exit == 1


def test_A06_close_out_at_official_close():
    """A6: filled but never crossed target -> CLOSE_OUT at official close."""
    bars = session_bars("TW", TW_DAY, "100", {3: ("100", "100", "99", "99.2")})
    r = rc.reconcile(tw_order(), {"1m": bars}, off("100", "100.5", "99", "98.7"), TW_RULES)
    assert r.fill_status == rc.CLOSE_OUT and r.sell_price_exec == D("98.7")
    assert r.mae_pct < 0 and r.mfe_pct >= 0


def test_A07_limit_down_lock_flag():
    """A7: TW close equals limit-down -> booked + LIMIT_DOWN_LOCK."""
    bars = session_bars("TW", TW_DAY, "92", {2: ("99", "99", "95", "95")})
    r = rc.reconcile(tw_order(), {"1m": bars}, off("99.8", "99.8", "90", "90"), TW_RULES)
    assert r.fill_status == rc.CLOSE_OUT and r.sell_price_exec == D("90")
    assert rc.LIMIT_DOWN_LOCK in r.flags


def test_A08_fallback_5m():
    """A8: no 1m bars, 5m available -> use 5m and flag FALLBACK_5M (09:00-09:04 bar not scanned)."""
    b5 = session_bars("TW", TW_DAY, "100", {0: ("100", "100", "99", "100"), 2: ("100", "100", "99", "100"),
                                            3: ("100", "101", "100", "100")}, interval=5)
    r = rc.reconcile(tw_order(), {"1m": [], "5m": b5}, off("100", "101", "99", "100"), TW_RULES)
    assert r.bar_source == "5m" and rc.FALLBACK_5M in r.flags
    assert r.buy_time.startswith("2026-12-02T09:10")
    assert r.fill_status == rc.TAKE_PROFIT and r.sell_time.startswith("2026-12-02T09:15")
    assert any(w[0] == "DATA_MISSING_1M" for w in r.warnings)


def test_A08_low_bar_count_degrades():
    short = session_bars("TW", TW_DAY, "100", n=100)
    b5 = session_bars("TW", TW_DAY, "100", interval=5)
    r = rc.reconcile(tw_order(), {"1m": short, "5m": b5}, off("100", "100", "100", "100"), TW_RULES)
    assert r.bar_source == "5m" and any(w[0] == "BAR_COUNT_LOW" for w in r.warnings)


def test_A09_tw_daily_only_ambiguous_conservative():
    """A9: daily only, O > buy, L < buy, H > target -> CLOSE_OUT + AMBIGUOUS_CONSERVATIVE."""
    r = rc.reconcile(tw_order(), None, off("100", "101", "99", "99.8"), TW_RULES)
    assert r.fill_status == rc.CLOSE_OUT and r.buy_price_exec == D("99.5") and r.sell_price_exec == D("99.8")
    assert rc.AMBIGUOUS_CONSERVATIVE in r.flags and rc.FALLBACK_DAILY in r.flags


def test_tw_daily_fallback_table():
    # open fill + high > target -> TP (order is certain)
    r = rc.reconcile(tw_order(), None, off("99.5", "101", "99", "100"), TW_RULES)
    assert r.fill_status == rc.TAKE_PROFIT and r.buy_price_exec == D("99.5")
    # open fill + high <= target -> close out
    r = rc.reconcile(tw_order(), None, off("99", "100.5", "98.5", "99.9"), TW_RULES)
    assert r.fill_status == rc.CLOSE_OUT
    # L == buy only touches -> no fill
    r = rc.reconcile(tw_order(), None, off("100", "101", "99.5", "100"), TW_RULES)
    assert r.fill_status == rc.NO_FILL
    # L > buy -> no fill
    r = rc.reconcile(tw_order(), None, off("100", "101", "99.8", "100"), TW_RULES)
    assert r.fill_status == rc.NO_FILL


def test_A10_us_daily_only_never_take_profit():
    """A10: US daily-only with O <= buy and H > target -> CLOSE_OUT + FALLBACK_DAILY."""
    r = rc.reconcile(us_order(), None, off("99.90", "103", "99.5", "100.4"), US_RULES)
    assert r.fill_status == rc.CLOSE_OUT and r.buy_price_exec == D("99.90")
    assert rc.FALLBACK_DAILY in r.flags
    r2 = rc.reconcile(us_order(), None, off("100.5", "103", "99.5", "100.4"), US_RULES)
    assert r2.fill_status == rc.CLOSE_OUT and r2.buy_price_exec == D("100.00")
    r3 = rc.reconcile(us_order(), None, off("100.5", "103", "100", "100.4"), US_RULES)
    assert r3.fill_status == rc.NO_FILL


def test_A11_us_halt_at_close_pending_review():
    """A11: halted at close -> PENDING_REVIEW + HALT_ANOMALY (not booked)."""
    halted = rc.OfficialDaily(D("100"), D("101"), D("99"), None, halted=True)
    r = rc.reconcile(us_order(), {"1m": session_bars("US", US_DAY, "100")}, halted, US_RULES)
    assert r.fill_status == rc.PENDING_REVIEW and rc.HALT_ANOMALY in r.flags


def test_us_open_fill_uses_less_favourable_open():
    bars = session_bars("US", US_DAY, "100.5", {0: ("99.95", "100.2", "99.9", "100.1"), 30: ("101", "101.5", "101", "101.2")})
    # official open 100.05 > buy: the higher (worse) open decides -> no open fill; bar 0 low 99.9 < buy -> fill at buy
    r = rc.reconcile(us_order(), {"1m": bars}, off("100.05", "101.5", "99.9", "101"), US_RULES)
    assert r.buy_price_exec == D("100.00") and r.notes.get("open_diff")
    assert r.fill_status == rc.TAKE_PROFIT and r.sell_time.startswith("2026-12-02T10:00")
    r2 = rc.reconcile(us_order(), {"1m": bars}, off("99.95", "101.5", "99.9", "101"), US_RULES)
    assert r2.buy_price_exec == D("99.95") and r2.notes.get("buy_at_open")


def test_us_close_mismatch_flag():
    bars = session_bars("US", US_DAY, "100.3", {1: ("100", "100", "99.9", "100")})
    r = rc.reconcile(us_order(), {"1m": bars}, off("100.2", "100.5", "99.9", "99.5"), US_RULES)
    assert r.fill_status == rc.CLOSE_OUT and r.sell_price_exec == D("99.5")
    assert rc.CLOSE_MISMATCH in r.flags


def test_A02_capped_target_not_taken_intraday():
    """A2: TARGET_AT_LIMIT_UP -> no intraday take-profit; exit at close."""
    order = rc.OrderSpec("TW", TW_DAY, D("100"), D("110"), D("100"), True, D("90"))
    bars = session_bars("TW", TW_DAY, "105", {5: ("100", "100", "99", "100"), 20: ("110", "110", "109", "110")})
    r = rc.reconcile(order, {"1m": bars}, off("101", "110", "99", "110"), TW_RULES)
    assert r.fill_status == rc.CLOSE_OUT and r.sell_price_exec == D("110")
    assert rc.TARGET_AT_LIMIT_UP in r.flags


def test_A20_holiday_after_lock_all_no_fill():
    """A20: market closed after orders were locked -> NO_FILL + HOLIDAY_CANCELLED."""
    o = rc.OrderSpec("TW", TW_DAY, D("99.5"), D("100.5"), D("100"), holiday_cancelled=True)
    r = rc.reconcile(o, None, None, TW_RULES)
    assert r.fill_status == rc.NO_FILL and rc.HOLIDAY_CANCELLED in r.flags


def test_reconcile_is_pure_and_deterministic():
    bars = session_bars("TW", TW_DAY, "100", {10: ("100", "101", "99", "100")})
    a = rc.reconcile(tw_order(), {"1m": bars}, off("100", "101", "99", "100"), TW_RULES)
    b = rc.reconcile(tw_order(), {"1m": bars}, off("100", "101", "99", "100"), TW_RULES)
    assert a == b


def test_nofill_counterfactual():
    """Open 102, high 103.2: hits O*1.01 but not O*1.02, so a hardcoded 1.01 would fail this test."""
    bars = session_bars("TW", TW_DAY, "102", {0: ("102", "102", "102", "102"), 3: ("102", "103.2", "102", "103")})
    r = rc.reconcile(tw_order(), {"1m": bars}, off("102", "103.2", "101.9", "103"), TW_RULES)
    assert r.fill_status == rc.NO_FILL
    cf = r.counterfactual
    assert cf["cf_gap_pct"] == D("0.020000") and cf["cf_open_hit_target"] is False
    assert cf["cf_open_to_close_pct"] == D("0.009804")


def test_tw_close_compare_uses_1330_auction_bar_not_scanning():
    from datetime import timedelta
    from daytrade.types import Bar
    bars = session_bars("TW", TW_DAY, "100", {10: ("100", "100", "99", "99.6")}, n=265)
    t1330 = bars[0].start.replace(hour=13, minute=30)
    bars.append(Bar(t1330, D("103"), D("103"), D("103"), D("103"), 5000))  # closing auction above target
    r = rc.reconcile(tw_order(), {"1m": bars}, off("100", "103", "99", "103"), TW_RULES)
    assert rc.CLOSE_MISMATCH not in r.flags          # last bar 103 == official close
    assert r.fill_status == rc.CLOSE_OUT and r.sell_price_exec == D("103")  # 13:30 bar never used as TP
