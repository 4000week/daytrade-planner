"""Post-market reconciliation engine (spec chapter 7). Pure functions only:
no clock, network or database access."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal

from daytrade.calendar import local_dt
from daytrade.money import D, round_half_up
from daytrade.types import Bar, TwVolumeReference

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
    volume_match_tolerance: Decimal = Decimal("0.005")   # TW only (spec 7.4.3)
    max_gap_minutes_1m: int = 15                         # TW only (spec 7.4.3)
    target_multiplier: Decimal = Decimal("1.02")

    @staticmethod
    def from_params(params: dict) -> "MarketRules":
        m = params["market"]
        if m == "TW":
            tw = params["tw"]
            return MarketRules("TW", tw["session_open"], tw["sell_scan_end"],
                               int(params["min_bar_count"]), D(params["close_mismatch_threshold"]),
                               D(tw.get("volume_match_tolerance", "0.005")), int(tw.get("max_gap_minutes_1m", 15)),
                               D(tw["target_multiplier"]))
        us = params["us"]
        return MarketRules("US", us["session_open"], us["session_last_bar"],
                           int(params["min_bar_count"]), D(params["close_mismatch_threshold"]),
                           target_multiplier=D(us["target_multiplier"]))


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


TW_LOT_SHARES = 1000   # Fugle TW candle volume is in lots (張)
FUGLE = "fugle"


def _lots_text(shares: int) -> str:
    if shares % TW_LOT_SHARES == 0:
        return f"{shares // TW_LOT_SHARES:,} 張"
    return f"{Decimal(shares) / TW_LOT_SHARES:,.3f} 張"


def _max_gap_minutes(bars: list[Bar], rules: MarketRules, trade_date: str) -> int:
    """Longest run of consecutive minutes in [session_open, scan_end] without a 1m bar."""
    start = local_dt(rules.market, trade_date, rules.session_open)
    end = local_dt(rules.market, trade_date, rules.scan_end)
    have = {b.start for b in bars if start <= b.start <= end}
    longest = run = 0
    t = start
    while t <= end:
        if t in have:
            run = 0
        else:
            run += 1
            longest = max(longest, run)
        t += timedelta(minutes=1)
    return longest


def _volume_check(total: int, ref: TwVolumeReference, tol: Decimal) -> tuple[str | None, str, bool]:
    """Returns (matched kind 'regular' | 'raw' | None, mismatch description, definite).

    definite=False: only raw is known (regular not computable) and raw does not match. The
    MI_INDEX figure may already be the complete version (odd lots, fixed price, block
    trades included), so the mismatch proves nothing and the volume is undetermined."""
    if ref.raw is not None and ref.raw > 0 and Decimal(total) > Decimal(ref.raw) * (1 + tol):
        diff = (Decimal(total) - ref.raw) / ref.raw
        return None, (f"1 分 K 合計 {_lots_text(total)}，比官方成交股數 {_lots_text(ref.raw)} 還多，"
                      f"差 {round_half_up(diff * 100, 1)}%"), True
    best = None
    for kind, val in (("regular", ref.regular), ("raw", ref.raw)):
        if val is None or val <= 0:
            continue
        diff = abs(Decimal(total) - val) / val
        if diff <= tol:
            return kind, "", True
        if best is None or diff < best[2]:
            best = (kind, val, diff)
    definite = ref.regular is not None
    if best is None:
        return None, f"1 分 K 合計 {_lots_text(total)}，官方成交量為 0", definite
    label = "官方一般交易" if best[0] == "regular" else "官方成交股數（未扣除零股、盤後定價與鉅額交易）"
    return None, (f"1 分 K 合計 {_lots_text(total)}，{label} {_lots_text(best[1])}，"
                  f"差 {round_half_up(best[2] * 100, 1)}%"), definite


def _verify_tw(raw: list[Bar], rules: MarketRules, trade_date: str, provider: str | None,
               ref: TwVolumeReference | None, close_official: Decimal | None, interval: int):
    """TW completeness check against official volume + close (+ max gap for 1m), spec 7.4.3.
    Returns (None, notes, []) when not verifiable, else (complete?, notes, reasons).
    Volume undetermined (only raw known and it does not match) is not verifiable unless the
    close or max-gap rule already proves the bars incomplete."""
    if (rules.market != "TW" or provider != FUGLE or ref is None or not ref.available() or not raw
            or close_official is None or close_official <= 0):
        return None, {}, []
    total = sum(int(b.volume or 0) for b in raw) * TW_LOT_SHARES
    notes = {"bar_volume_lots": total // TW_LOT_SHARES, "ref_raw_shares": ref.raw,
             "ref_regular_shares": ref.regular}
    reasons = []
    kind, why, definite = _volume_check(total, ref, rules.volume_match_tolerance)
    undetermined = kind is None and not definite
    if kind is None and definite:
        reasons.append(why)
    if undetermined:
        notes["volume_undetermined"] = why
    last = raw[-1].close
    diff = abs(last - close_official) / close_official
    if diff > rules.close_mismatch_threshold:
        reasons.append(f"最後一根 K 棒收盤 {last}，官方收盤 {close_official}，差 {round_half_up(diff * 100, 2)}%")
    if interval == 1:
        gap = _max_gap_minutes(raw, rules, trade_date)
        notes["max_gap_minutes"] = gap
        if gap > rules.max_gap_minutes_1m:
            reasons.append(f"{rules.session_open}–{rules.scan_end} 最長連續 {gap} 分鐘沒有 K 棒，"
                           f"超過上限 {rules.max_gap_minutes_1m} 分鐘")
    if reasons:
        notes["completeness"] = "verified_missing"
        return False, notes, reasons
    if undetermined:
        notes["completeness"] = "volume_undetermined"
        return None, notes, []
    notes["completeness"] = f"volume_match_{kind}"
    return True, notes, []


def select_source(bars: dict[str, list[Bar]] | None, rules: MarketRules, trade_date: str,
                  providers: dict[str, str] | None = None, volume_ref: TwVolumeReference | None = None,
                  close_official: Decimal | None = None):
    """Pick the bar source. Returns (source, scan_bars, all_bars, warnings, notes).

    TW (spec 7.4.3): with Fugle bars and an official volume reference, 1m bars are complete
    when volume, close and max gap all match, regardless of bar count (minutes without any
    trade produce no bar). Not verifiable -> min_bar_count rule with a BAR_COUNT_LOW warning
    only. US keeps the min_bar_count rule (a short day counts as DATA_MISSING_1M)."""
    bars = bars or {}
    providers = providers or {}
    notes: dict = {}
    warnings: list[tuple[str, str]] = []
    b1 = _session_bars(bars.get("1m") or [], rules, trade_date, 1)
    raw1 = _all_day_bars(bars.get("1m") or [], rules, trade_date)
    notes["bars_1m"] = len(raw1)
    if raw1:
        ok, n, reasons = _verify_tw(raw1, rules, trade_date, providers.get("1m"), volume_ref, close_official, 1)
        notes.update(n)
        if ok is True:
            return "1m", b1, raw1, warnings, notes
        if ok is False:
            notes["missing_reasons"] = reasons
            warnings.append(("DATA_MISSING_1M", "；".join(reasons)))
        else:
            notes["completeness"] = "bar_count_fallback" if rules.market == "TW" else "bar_count"
            if len(raw1) >= rules.min_bars_1m:
                return "1m", b1, raw1, warnings, notes
            low = f"1 分 K 只有 {len(raw1)} 根，低於門檻 {rules.min_bars_1m} 根"
            if rules.market == "TW" and "volume_undetermined" in notes:
                warnings.append(("BAR_COUNT_LOW", f"{low}；官方一般交易量尚未齊全，暫以根數判定"
                                                  f"（{notes['volume_undetermined']}）"))
            elif rules.market == "TW":
                warnings.append(("BAR_COUNT_LOW", f"{low}；無法取得官方成交量，暫以根數判定"))
            else:
                warnings.append(("BAR_COUNT_LOW", low))
                warnings.append(("DATA_MISSING_1M", low))
    else:
        notes["completeness"] = "no_bars"
        warnings.append(("DATA_MISSING_1M", "取不到 1 分 K"))
    b5 = _session_bars(bars.get("5m") or [], rules, trade_date, 5)
    raw5 = _all_day_bars(bars.get("5m") or [], rules, trade_date)
    if raw5:
        ok5, n5, r5 = _verify_tw(raw5, rules, trade_date, providers.get("5m"), volume_ref, close_official, 5)
        if n5:
            notes["completeness_5m"] = n5["completeness"]
            notes["bar_volume_lots_5m"] = n5["bar_volume_lots"]
            if r5:
                notes["missing_reasons_5m"] = r5
        if ok5 is True:
            return "5m", b5, raw5, warnings, notes
    if len(raw5) >= max(1, rules.min_bars_1m // 5):
        notes.setdefault("completeness_5m", "bar_count")
        return "5m", b5, raw5, warnings, notes
    return "daily", [], [], warnings, notes


def choose_source(bars: dict[str, list[Bar]] | None, rules: MarketRules, trade_date: str,
                  providers: dict[str, str] | None = None, volume_ref: TwVolumeReference | None = None,
                  close_official: Decimal | None = None):
    source, sbars, allbars, warnings, _ = select_source(bars, rules, trade_date, providers, volume_ref,
                                                        close_official)
    return source, sbars, allbars, warnings


def reconcile(order: OrderSpec, bars: dict[str, list[Bar]] | None, official: OfficialDaily | None,
              rules: MarketRules, providers: dict[str, str] | None = None,
              volume_ref: TwVolumeReference | None = None) -> ReconcileResult:
    """providers: bar interval -> provider name (e.g. {'1m': 'fugle'}); volume_ref: TWSE
    official volume reference (TW only). Both optional; without them TW falls back to the
    min_bar_count rule."""
    if order.holiday_cancelled:
        r = ReconcileResult(NO_FILL)
        r.add_flag(HOLIDAY_CANCELLED)
        return r
    if official is not None and official.halted:
        r = ReconcileResult(PENDING_REVIEW)
        r.add_flag(HALT_ANOMALY)
        return r
    close_official = official.close if official is not None else None
    source, sbars, allbars, warnings, src_notes = select_source(bars, rules, order.trade_date, providers,
                                                                volume_ref, close_official)
    if close_official is None:
        if order.market == "US" and source != "daily" and allbars:
            pass  # spec 7.3 step 4: fall back to 15:59 bar close
        else:
            r = ReconcileResult(PENDING_REVIEW, bar_source=source)
            r.add_flag(DATA_MISSING if official is None else HALT_ANOMALY)
            r.warnings = warnings
            r.notes.update(src_notes)
            return r
    if source == "daily":
        r = _reconcile_daily(order, official)
    elif order.market == "TW":
        r = _reconcile_tw_bars(order, sbars, official, rules, 1 if source == "1m" else 5)
    else:
        r = _reconcile_us_bars(order, sbars, allbars, official, rules)
    r.bar_source = source
    r.warnings = warnings + r.warnings
    r.notes.update(src_notes)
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
                    later_bars: list[Bar] | None, target_multiplier: Decimal = Decimal("1.02")) -> dict:
    cf: dict = {"cf_open_to_close_pct": None, "cf_open_hit_target": None, "cf_gap_pct": None}
    if open_p is not None and open_p > 0:
        if close_p is not None:
            cf["cf_open_to_close_pct"] = round_half_up((close_p - open_p) / open_p, 6)
        if order.prev_close:
            cf["cf_gap_pct"] = round_half_up((open_p - order.prev_close) / order.prev_close, 6)
        if later_bars is not None:
            tgt = open_p * target_multiplier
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
        r.counterfactual = _counterfactual(order, o, c, scan, rules.target_multiplier)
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
        r.counterfactual = _counterfactual(order, o_eff, c, bars[1:] if bars else None, rules.target_multiplier)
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
