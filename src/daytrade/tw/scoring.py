"""TW pre-market scoring (input-tw-scoring.md). Pure functions, Decimal only."""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal

from daytrade.types import DailyBar

EXCLUDED_INSUFFICIENT_HISTORY = "EXCLUDED_INSUFFICIENT_HISTORY"
EXCLUDED_INVALID_OHLC = "EXCLUDED_INVALID_OHLC"
T86_MISSING_DEGRADED = "T86_MISSING_DEGRADED"
EMPTY_DAY_INSUFFICIENT_PICKS = "EMPTY_DAY_INSUFFICIENT_PICKS"

_HUNDRED = Decimal("100")
_BASE_TREND_WEIGHT = Decimal("0.30")


def r4(x: Decimal, places: int = 4) -> Decimal:
    return x.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)


@dataclass
class ScoreResult:
    symbol: str
    excluded: str | None = None
    s_vol: Decimal | None = None
    s_range: Decimal | None = None
    s_ma5: Decimal | None = None
    s_ma20: Decimal | None = None
    s_inst: Decimal | None = None
    s_trend_inst: Decimal | None = None
    s_total: Decimal | None = None
    r_vol: Decimal | None = None
    avg_range_3d: Decimal | None = None
    avg_value_3d: Decimal | None = None
    ma5: Decimal | None = None
    ma20: Decimal | None = None
    f3: int | None = None
    i3: int | None = None
    flags: list[str] = field(default_factory=list)

    def features(self) -> dict:
        s = lambda x: None if x is None else str(x)  # noqa: E731
        return {
            "s_vol": s(self.s_vol), "s_range": s(self.s_range), "s_ma5": s(self.s_ma5),
            "s_ma20": s(self.s_ma20), "s_inst": s(self.s_inst), "s_trend_inst": s(self.s_trend_inst),
            "s_total": s(self.s_total), "r_vol": s(self.r_vol), "avg_range_3d": s(self.avg_range_3d),
            "avg_value_3d": s(self.avg_value_3d), "ma5": s(self.ma5), "ma20": s(self.ma20),
            "foreign_net_3d": self.f3, "trust_net_3d": self.i3, "flags": list(self.flags),
        }


def validate_history(history: list[DailyBar], sc: dict) -> str | None:
    """history newest first (d1 = history[0]). Returns exclusion flag or None."""
    need = max(int(sc["trend_and_inst"]["ma_long_days"]), int(sc["range"]["avg_days"]) + 1,
               int(sc["volume"]["mav_days"]))
    if len(history) < need:
        return EXCLUDED_INSUFFICIENT_HISTORY
    for b in history[:need]:
        if b.close is None:
            return EXCLUDED_INSUFFICIENT_HISTORY
    mav_days = int(sc["volume"]["mav_days"])
    vols = [b.volume for b in history[:mav_days]]
    if any(v is None for v in vols):
        return EXCLUDED_INSUFFICIENT_HISTORY
    if sum(Decimal(v) for v in vols) <= 0:
        return EXCLUDED_INSUFFICIENT_HISTORY
    n = int(sc["range"]["avg_days"])
    for i in range(n):
        b, prev = history[i], history[i + 1]
        if b.high is None or b.low is None or prev.close is None:
            return EXCLUDED_INVALID_OHLC
        if prev.close <= 0 or b.high < b.low:
            return EXCLUDED_INVALID_OHLC
    return None


def avg_range(history: list[DailyBar], days: int) -> Decimal:
    tot = Decimal(0)
    for i in range(days):
        tot += (history[i].high - history[i].low) / history[i + 1].close
    return tot / days


def score_volume(r_vol: Decimal, w: Decimal, vol: dict) -> Decimal:
    cap = vol["ratio_cap"]
    u = min(max(r_vol / cap, Decimal(0)), Decimal(1))
    s = _HUNDRED * w * u
    if r_vol < vol["ratio_threshold"]:
        s = s * vol["below_threshold_penalty"]
    return r4(s)


def score_range(a3: Decimal, w: Decimal, rg: dict) -> Decimal:
    if a3 < rg["sweet_min"]:
        d = rg["sweet_min"] - a3
    elif a3 > rg["sweet_max"]:
        d = a3 - rg["sweet_max"]
    else:
        d = Decimal(0)
    u = max(Decimal(0), Decimal(1) - d / rg["max_distance"])
    return r4(_HUNDRED * w * u)


def inst_points(f3: int, i3: int, ti: dict) -> Decimal:
    if f3 > 0 and i3 > 0:
        return ti["inst_both_buy_points"]
    if f3 > 0 or i3 > 0:
        if f3 + i3 > 0:
            return ti["inst_one_buy_net_pos_points"]
        return ti["inst_one_buy_net_nonpos_points"]
    return ti["inst_none_buy_points"]


def score_symbol(symbol: str, history: list[DailyBar], inst: list[tuple[int, int]] | None,
                 sc: dict) -> ScoreResult:
    """Score one candidate.

    history: daily bars newest first, ONLY dates < trade date (d1..d20+).
    inst: list of (foreign_net_shares, trust_net_shares) for d1..d3 (missing symbol already
          filled with 0 by caller); None means the whole-market T86 is unavailable (degraded).
    sc: tw.scoring as Decimals (config.tw_scoring_decimals).
    """
    res = ScoreResult(symbol=symbol)
    ex = validate_history(history, sc)
    if ex:
        res.excluded = ex
        res.flags.append(ex)
        return res
    w = sc["weights"]
    mav_days = int(sc["volume"]["mav_days"])
    mav5 = sum(Decimal(b.volume) for b in history[:mav_days]) / mav_days
    r_vol = Decimal(history[0].volume) / mav5
    if r_vol < 0:
        res.excluded = EXCLUDED_INVALID_OHLC
        res.flags.append(EXCLUDED_INVALID_OHLC)
        return res
    res.r_vol = r4(r_vol, 6)
    res.s_vol = score_volume(r_vol, w["volume_momentum"], sc["volume"])

    a3 = avg_range(history, int(sc["range"]["avg_days"]))
    res.avg_range_3d = r4(a3, 6)
    res.s_range = score_range(a3, w["range_fitness"], sc["range"])

    ti = sc["trend_and_inst"]
    scale = w["trend_and_inst"] / _BASE_TREND_WEIGHT
    ns, nl = int(ti["ma_short_days"]), int(ti["ma_long_days"])
    ma5 = sum(b.close for b in history[:ns]) / ns
    ma20 = sum(b.close for b in history[:nl]) / nl
    c1 = history[0].close
    res.ma5, res.ma20 = r4(ma5, 6), r4(ma20, 6)
    res.s_ma5 = r4((ti["ma_short_points"] if c1 >= ma5 else Decimal(0)) * scale)
    res.s_ma20 = r4((ti["ma_long_points"] if c1 >= ma20 else Decimal(0)) * scale)
    if inst is None:
        res.s_inst = r4(Decimal(0))
        res.flags.append(T86_MISSING_DEGRADED)
    else:
        lb = int(ti["inst_lookback_days"])
        rows = list(inst[:lb]) + [(0, 0)] * max(0, lb - len(inst))
        res.f3 = sum(int(f) for f, _ in rows)
        res.i3 = sum(int(t) for _, t in rows)
        res.s_inst = r4(inst_points(res.f3, res.i3, ti) * scale)
    res.s_trend_inst = r4(res.s_ma5 + res.s_ma20 + res.s_inst)
    res.s_total = r4(res.s_vol + res.s_range + res.s_trend_inst)
    vals = [b.value for b in history[:3] if b.value is not None]
    res.avg_value_3d = (sum(vals) / len(vals)) if len(vals) == 3 else Decimal(0)
    return res


def sort_key(r: ScoreResult):
    """Tie-break: S_total desc, avg_value_3d desc, R_vol desc, symbol asc."""
    return (-r.s_total, -(r.avg_value_3d or Decimal(0)), -(r.r_vol or Decimal(0)), r.symbol)


def rank_and_pick(results: list[ScoreResult], groups: dict[str, str], max_per_group: int,
                  max_picks: int, min_picks: int) -> tuple[list[ScoreResult], list[ScoreResult], str | None]:
    """Returns (ranked, picks, empty_reason)."""
    ranked = sorted([r for r in results if r.excluded is None], key=sort_key)
    picks: list[ScoreResult] = []
    used: dict[str, int] = {}
    for r in ranked:
        g = groups.get(r.symbol) or f"__{r.symbol}"
        if used.get(g, 0) >= max_per_group:
            continue
        picks.append(r)
        used[g] = used.get(g, 0) + 1
        if len(picks) >= max_picks:
            break
    if len(picks) < min_picks:
        return ranked, [], EMPTY_DAY_INSUFFICIENT_PICKS
    return ranked, picks, None
