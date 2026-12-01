"""Post-market reconciliation engine (spec chapter 7). Pure functions only:
no clock, network or database access."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal

from daytrade.calendar import local_dt
from daytrade.money import D, round_half_up
from daytrade.types import Bar

NO_FILL = "NO_FILL"
TAKE_PROFIT = "TAKE_PROFIT"
CLOSE_OUT = "CLOSE_OUT"
SKIPPED_ZERO_QTY = "SKIPPED_ZERO_QTY"
PENDING_REVIEW = "PENDING_REVIEW"

FALLBACK_5M = "FALLBACK_5M"
FALLBACK_DAILY = "FALLBACK_DAILY"
AMBIGUOUS_CONSERVATIVE = "AMBIGUOUS_CONSERVATIVE"
LIMIT_DOWN_LOCK = "LIMIT_DOWN_LOCK"
TARGET_AT_LIMIT_UP = "TARGET_AT_LIMIT_UP"
HALT_ANOMALY = "HALT_ANOMALY"
CLOSE_MISMATCH = "CLOSE_MISMATCH"
DATA_REVISED = "DATA_REVISED"
# Phase 1 extensions
HOLIDAY_CANCELLED = "HOLIDAY_CANCELLED"
DATA_MISSING = "DATA_MISSING"


@dataclass(frozen=True)
class OrderSpec:
    market: str
    trade_date: str
    buy_price: Decimal
    target_price: Decimal
    prev_close: Decimal
    target_capped: bool = False
    limit_down: Decimal | None = None
    holiday_cancelled: bool = False


@dataclass(frozen=True)
class OfficialDaily:
    open: Decimal | None
    high: Decimal | None
    low: Decimal | None
    close: Decimal | None
    halted: bool = False


@dataclass(frozen=True)
class MarketRules:
    market: str
    session_open: str          # TW 09:00, US 09:30
    scan_end: str              # last bar start for 1m scanning (TW 13:24, US 15:59)
    min_bars_1m: int
    close_mismatch_threshold: Decimal = Decimal("0.005")

    @staticmethod
    def from_params(params: dict) -> "MarketRules":
        m = params["market"]
        if m == "TW":
            return MarketRules("TW", params["tw"]["session_open"], params["tw"]["sell_scan_end"],
                               int(params["min_bar_count"]), D(params["close_mismatch_threshold"]))
        return MarketRules("US", params["us"]["session_open"], params["us"]["session_last_bar"],
                           int(params["min_bar_count"]), D(params["close_mismatch_threshold"]))


@dataclass
class ReconcileResult:
    fill_status: str
    buy_price_exec: Decimal | None = None
    buy_time: str | None = None
    sell_price_exec: Decimal | None = None
    sell_time: str | None = None
    bar_source: str | None = None
    flags: list[str] = field(default_factory=list)
    mae_pct: Decimal | None = None
    mfe_pct: Decimal | None = None
    bars_to_exit: int | None = None
    counterfactual: dict | None = None
    warnings: list[tuple[str, str]] = field(default_factory=list)   # (code, detail)
    notes: dict = field(default_factory=dict)

    def add_flag(self, f: str) -> None:
        if f not in self.flags:
            self.flags.append(f)


def _session_bars(bars: list[Bar], rules: MarketRules, trade_date: str, interval_min: int) -> list[Bar]:
    start = local_dt(rules.market, trade_date, rules.session_open)
    # last allowed bar must END no later than scan_end + 1 minute
    end_excl = local_dt(rules.market, trade_date, rules.scan_end) + timedelta(minutes=1)
    out = [b for b in bars if b.start >= start and b.start + timedelta(minutes=interval_min) <= end_excl]
    out.sort(key=lambda b: b.start)
    return out


def _all_day_bars(bars: list[Bar], rules: MarketRules, trade_date: str) -> list[Bar]:
    start = local_dt(rules.market, trade_date, rules.session_open)
    if rules.market == "TW":
        # include the 13:30 closing-auction bar (if the vendor provides one) for close comparison
        close = local_dt("TW", trade_date, "13:30")
        sel = [b for b in bars if start <= b.start <= close]
    else:
        close = local_dt("US", trade_date, "16:00")
        sel = [b for b in bars if start <= b.start < close]
    return sorted(sel, key=lambda b: b.start)


def choose_source(bars: dict[str, list[Bar]] | None, rules: MarketRules, trade_date: str):
    bars = bars or {}
    b1 = _session_bars(bars.get("1m") or [], rules, trade_date, 1)
    raw1 = _all_day_bars(bars.get("1m") or [], rules, trade_date)
    if len(raw1) >= rules.min_bars_1m:
        return "1m", b1, raw1, []
    warnings = []
    if raw1:
        warnings.append(("BAR_COUNT_LOW", f"1 分 K 只有 {len(raw1)} 根，低於門檻 {rules.min_bars_1m} 根"))
    else:
        warnings.append(("DATA_MISSING_1M", "取不到 1 分 K"))
    b5 = _session_bars(bars.get("5m") or [], rules, trade_date, 5)
    raw5 = _all_day_bars(bars.get("5m") or [], rules, trade_date)
    if len(raw5) >= max(1, rules.min_bars_1m // 5):
        return "5m", b5, raw5, warnings
    return "daily", [], [], warnings


def reconcile(order: OrderSpec, bars: dict[str, list[Bar]] | None, official: OfficialDaily | None,
              rules: MarketRules) -> ReconcileResult:
    if order.holiday_cancelled:
        r = ReconcileResult(NO_FILL)
        r.add_flag(HOLIDAY_CANCELLED)
        return r
    if official is not None and official.halted:
        r = ReconcileResult(PENDING_REVIEW)
        r.add_flag(HALT_ANOMALY)
        return r
    source, sbars, allbars, warnings = choose_source(bars, rules, order.trade_date)
    close_official = official.close if official is not None else None
    if close_official is None:
        if order.market == "US" and source != "daily" and allbars:
            pass  # spec 7.3 step 4: fall back to 15:59 bar close
        else:
            r = ReconcileResult(PENDING_REVIEW, bar_source=source)
            r.add_flag(DATA_MISSING if official is None else HALT_ANOMALY)
            r.warnings = warnings
            return r
    if source == "daily":
        r = _reconcile_daily(order, official)
    elif order.market == "TW":
        r = _reconcile_tw_bars(order, sbars, official, rules, 1 if source == "1m" else 5)
    else:
        r = _reconcile_us_bars(order, sbars, allbars, official, rules)
    r.bar_source = source
    r.warnings = warnings + r.warnings
    if source == "5m":
        r.add_flag(FALLBACK_5M)
    if source == "daily":
        r.add_flag(FALLBACK_DAILY)
    # close mismatch check (last regular-session bar vs official)
    if allbars and close_official is not None and close_official > 0:
        diff = abs(allbars[-1].close - close_official) / close_official
        r.notes["last_bar_close"] = str(allbars[-1].close)
        if diff > rules.close_mismatch_threshold:
            r.add_flag(CLOSE_MISMATCH)
            r.warnings.append(("CLOSE_MISMATCH", f"差異 {round_half_up(diff * 100, 3)}%"))
    if order.target_capped:
        r.add_flag(TARGET_AT_LIMIT_UP)
    if (order.market == "TW" and r.fill_status == CLOSE_OUT and order.limit_down is not None
            and r.sell_price_exec == order.limit_down):
        r.add_flag(LIMIT_DOWN_LOCK)
    return r


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def _risk(r: ReconcileResult, path: list[Bar], buy_exec: Decimal, exit_price: Decimal) -> None:
    lows = [b.low for b in path] + [exit_price]
    highs = [b.high for b in path] + [exit_price]
    r.mae_pct = round_half_up(min(Decimal(0), (min(lows) - buy_exec) / buy_exec), 6)
    r.mfe_pct = round_half_up(max(Decimal(0), (max(highs) - buy_exec) / buy_exec), 6)


def _counterfactual(order: OrderSpec, open_p: Decimal | None, close_p: Decimal | None,
                    later_bars: list[Bar] | None) -> dict:
    cf: dict = {"cf_open_to_close_pct": None, "cf_open_hit_target": None, "cf_gap_pct": None}
    if open_p is not None and open_p > 0:
        if close_p is not None:
            cf["cf_open_to_close_pct"] = round_half_up((close_p - open_p) / open_p, 6)
        if order.prev_close:
            cf["cf_gap_pct"] = round_half_up((open_p - order.prev_close) / order.prev_close, 6)
        if later_bars is not None:
            tgt = open_p * Decimal("1.01")
            cf["cf_open_hit_target"] = any(b.high > tgt for b in later_bars)
    return cf


def _reconcile_tw_bars(order: OrderSpec, bars: list[Bar], official: OfficialDaily | None,
                       rules: MarketRules, interval: int) -> ReconcileResult:
    open_dt = local_dt("TW", order.trade_date, rules.session_open)
    first_scan = open_dt + timedelta(minutes=interval)   # the bar containing 09:00 is never scanned
    o = official.open if official and official.open is not None else (bars[0].open if bars else None)
    c = official.close
    scan = [b for b in bars if b.start >= first_scan]
    r = ReconcileResult(NO_FILL)
    k_buy = None
    if o is not None and o <= order.buy_price:
        r.buy_price_exec, r.buy_time, k_buy = o, _iso(open_dt), -1
        r.notes["buy_at_open"] = True
    else:
        for i, b in enumerate(scan):
            if b.low < order.buy_price:
                r.buy_price_exec, r.buy_time, k_buy = order.buy_price, _iso(b.start), i
                break
    if k_buy is None:
        r.counterfactual = _counterfactual(order, o, c, scan)
        return r
    after = scan[k_buy + 1:]
    if not order.target_capped:
        for j, b in enumerate(after):
            if b.high > order.target_price:
                r.fill_status = TAKE_PROFIT
                r.sell_price_exec = order.target_price
                r.sell_time = _iso(b.start)
                r.bars_to_exit = j + 1
                _risk(r, after[: j + 1], r.buy_price_exec, order.target_price)
                return r
    r.fill_status = CLOSE_OUT
    r.sell_price_exec = c
    r.sell_time = _iso(local_dt("TW", order.trade_date, "13:30"))
    r.bars_to_exit = len(after)
    _risk(r, after, r.buy_price_exec, c)
    return r


def _reconcile_us_bars(order: OrderSpec, bars: list[Bar], allbars: list[Bar], official: OfficialDaily | None,
                       rules: MarketRules) -> ReconcileResult:
    open_dt = local_dt("US", order.trade_date, rules.session_open)
    r = ReconcileResult(NO_FILL)
    o1 = bars[0].open if bars and bars[0].start == open_dt else None
    off_open = official.open if official else None
    if o1 is not None and off_open is not None:
        o_eff = max(o1, off_open)
        if o1 != off_open:
            r.notes["open_diff"] = {"bar_open": str(o1), "official_open": str(off_open)}
    else:
        o_eff = o1 if o1 is not None else off_open
    if official is not None and official.close is not None:
        c = official.close
    else:
        c = allbars[-1].close
        r.notes["close_source"] = "bar_15_59"
    k_buy = None
    if o_eff is not None and o1 is not None and o_eff <= order.buy_price:
        r.buy_price_exec, r.buy_time, k_buy = o_eff, _iso(bars[0].start), 0
        r.notes["buy_at_open"] = True
    else:
        for i, b in enumerate(bars):
            if b.low < order.buy_price:
                r.buy_price_exec, r.buy_time, k_buy = order.buy_price, _iso(b.start), i
                break
    if k_buy is None:
        r.counterfactual = _counterfactual(order, o_eff, c, bars[1:] if bars else None)
        return r
    after = bars[k_buy + 1:]
    for j, b in enumerate(after):
        if b.high > order.target_price:
            r.fill_status = TAKE_PROFIT
            r.sell_price_exec = order.target_price
            r.sell_time = _iso(b.start)
            r.bars_to_exit = j + 1
            _risk(r, after[: j + 1], r.buy_price_exec, order.target_price)
            return r
    r.fill_status = CLOSE_OUT
    r.sell_price_exec = c
    r.sell_time = _iso(local_dt("US", order.trade_date, "16:00"))
    r.bars_to_exit = len(after)
    _risk(r, after, r.buy_price_exec, c)
    return r


def _reconcile_daily(order: OrderSpec, official: OfficialDaily) -> ReconcileResult:
    o, h, l_, c = official.open, official.high, official.low, official.close
    b, t = order.buy_price, order.target_price
    r = ReconcileResult(NO_FILL)
    if o is None or h is None or l_ is None:
        r.fill_status = PENDING_REVIEW
        r.add_flag(DATA_MISSING)
        return r
    open_iso = _iso(local_dt(order.market, order.trade_date, "09:00" if order.market == "TW" else "09:30"))
    close_iso = _iso(local_dt(order.market, order.trade_date, "13:30" if order.market == "TW" else "16:00"))
    if order.market == "TW":
        if o <= b:
            r.buy_price_exec, r.buy_time = o, open_iso
            if h > t and not order.target_capped:
                r.fill_status, r.sell_price_exec, r.sell_time = TAKE_PROFIT, t, None
                return r
            r.fill_status, r.sell_price_exec, r.sell_time = CLOSE_OUT, c, close_iso
            return r
        if l_ < b:
            r.buy_price_exec = b
            r.fill_status, r.sell_price_exec, r.sell_time = CLOSE_OUT, c, close_iso
            if h > t:
                r.add_flag(AMBIGUOUS_CONSERVATIVE)
            return r
        r.counterfactual = _counterfactual(order, o, c, None)
        return r
    # US: never recognise intraday take-profit on daily data
    if o <= b:
        r.buy_price_exec, r.buy_time = o, open_iso
    elif l_ < b:
        r.buy_price_exec = b
    else:
        r.counterfactual = _counterfactual(order, o, c, None)
        return r
    r.fill_status, r.sell_price_exec, r.sell_time = CLOSE_OUT, c, close_iso
    return r
