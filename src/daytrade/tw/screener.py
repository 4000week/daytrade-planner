"""TW pre-market screener: hard filters TW-H1..H5 + scoring + diversification (spec 5.1)."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import Decimal

from daytrade import config as cfg
from daytrade.money import D, round_half_up
from daytrade.tw import scoring as sc_mod
from daytrade.tw.ticks import limit_down, limit_up
from daytrade.types import Alert, DailyBar

_ORDINARY = re.compile(r"^[1-9]\d{3}$")


@dataclass
class TwScreenInput:
    trade_date: str
    history: dict[str, list[DailyBar]]          # newest first, dates < trade_date only
    names: dict[str, str]
    daytrade_set: set[str] | None               # None = list unavailable
    daytrade_suspended: set[str] = field(default_factory=set)
    punish_set: set[str] | None = field(default_factory=set)
    notice_set: set[str] | None = field(default_factory=set)
    exright_set: set[str] | None = field(default_factory=set)
    groups: dict[str, str] | None = None        # symbol -> TWSE industry code
    t86: dict[str, dict[str, tuple[int, int]]] | None = None  # date -> symbol -> (foreign, trust)
    t86_dates: list[str] = field(default_factory=list)        # d1..d3
    source_alerts: list[Alert] = field(default_factory=list)  # data-layer alerts to keep
    missing_notes: list[str] = field(default_factory=list)    # why each missing dataset could not be had


@dataclass
class TwScreenOutput:
    candidates: list[dict]
    picks: list[dict]
    empty_reason: str | None
    alerts: list[Alert]


def is_ordinary_share(symbol: str, name: str | None) -> bool:
    return bool(_ORDINARY.match(symbol)) and not symbol.startswith("91")


def _why(inp: TwScreenInput) -> str:
    return "原因：" + "；".join(inp.missing_notes) + "。" if inp.missing_notes else ""


def screen(inp: TwScreenInput, params: dict) -> TwScreenOutput:
    alerts: list[Alert] = list(inp.source_alerts)
    missing = [n for n, v in (("當沖標的名單", inp.daytrade_set), ("處置股公告", inp.punish_set),
                              ("注意股公告", inp.notice_set), ("除權息資料", inp.exright_set)) if v is None]
    if missing:
        alerts.append(Alert("critical", "DATA_MISSING_DAILY",
                            f"台股盤前必要資料取不到：{'、'.join(missing)}；本日台股空手。"
                            "處置股、注意股與除權息資料一律不沿用舊快照；當沖標的名單只在有前一交易日快照時才沿用。"
                            + _why(inp),
                            {"missing": missing, "reasons": list(inp.missing_notes)}))
        return TwScreenOutput([], [], "DATA_MISSING_DAILY", alerts)
    if not inp.history:
        alerts.append(Alert("critical", "DATA_MISSING_DAILY", "台股盤前日線資料取不到；本日台股空手。" + _why(inp),
                            {"reasons": list(inp.missing_notes)}))
        return TwScreenOutput([], [], "DATA_MISSING_DAILY", alerts)

    sc = cfg.tw_scoring_decimals(params)
    tw = params["tw"]
    price_min, price_max = D(tw["price_min"]), D(tw["price_max"])
    avg_vol_min = D(tw["avg_vol_3d_min_lots"]) * int(tw["lot_size"])
    vol1_min = D(tw["vol_1d_min_lots"]) * int(tw["lot_size"])
    val_min = D(tw["avg_value_3d_min"])
    rmin, rmax = D(tw["range_3d_min"]), D(tw["range_3d_max"])
    limit_pct = D(tw["limit_pct"])

    t86_ok = inp.t86 is not None and all(d in inp.t86 for d in inp.t86_dates) and len(inp.t86_dates) > 0
    if not t86_ok:
        alerts.append(Alert("warning", sc_mod.T86_MISSING_DEGRADED,
                            "證交所三大法人買賣超（T86）全市場資料取不到，法人籌碼分數一律以 0 計算，其餘照常評分。",
                            {"dates": inp.t86_dates}))
    if inp.groups is None:
        alerts.append(Alert("warning", "INDUSTRY_MISSING",
                            "證交所產業別資料取不到，本日族群分散改以個股各自為一組。"))

    candidates: list[dict] = []
    scored: list[sc_mod.ScoreResult] = []
    for symbol in sorted(inp.history):
        name = inp.names.get(symbol, "")
        if not is_ordinary_share(symbol, name):
            continue
        if inp.groups is not None and symbol not in inp.groups:
            continue  # not a listed company (ETF/TDR/etc.)
        hist = inp.history[symbol]
        reasons: list[str] = []
        feats: dict = {}
        if symbol not in inp.daytrade_set or symbol in inp.daytrade_suspended:
            reasons.append("TW-H1")
        if (symbol in inp.punish_set or symbol in inp.notice_set or symbol in inp.exright_set
                or "KY" in name.upper()):
            reasons.append("TW-H2")
        ex = sc_mod.validate_history(hist, sc)
        if ex:
            reasons.append(ex)
        else:
            d1 = hist[0]
            feats["prev_close"] = str(d1.close)
            if not (price_min <= d1.close <= price_max):
                reasons.append("TW-H3")
            vols3 = [Decimal(b.volume or 0) for b in hist[:3]]
            vals3 = [b.value or Decimal(0) for b in hist[:3]]
            avg_vol3 = sum(vols3) / 3
            avg_val3 = sum(vals3) / 3
            feats.update(avg_vol_3d_lots=str(round_half_up(avg_vol3 / int(tw["lot_size"]), 1)),
                         vol_1d_lots=str(round_half_up(Decimal(d1.volume) / int(tw["lot_size"]), 1)),
                         avg_value_3d=str(round_half_up(avg_val3, 0)))
            if avg_vol3 < avg_vol_min or Decimal(d1.volume) < vol1_min or avg_val3 < val_min:
                reasons.append("TW-H4")
            a3 = sc_mod.avg_range(hist, 3)
            feats["avg_range_3d"] = str(round_half_up(a3, 6))
            d2c = hist[1].close
            at_limit = d1.close in (limit_up(d2c, limit_pct), limit_down(d2c, limit_pct))
            if not (rmin <= a3 <= rmax) or at_limit:
                reasons.append("TW-H5")
        passed = not reasons
        row = {"symbol": symbol, "name": name, "passed_hard": passed, "reject_reasons": reasons,
               "features": feats, "score": None, "rank": None,
               "group_key": (inp.groups or {}).get(symbol), "selected": False}
        candidates.append(row)
        if passed:
            inst = None
            if t86_ok:
                inst = [inp.t86[d].get(symbol, (0, 0)) for d in inp.t86_dates]
            r = sc_mod.score_symbol(symbol, hist, inst, sc)
            row["features"].update(r.features())
            if r.excluded:
                row["passed_hard"] = False
                row["reject_reasons"].append(r.excluded)
            else:
                row["score"] = str(r.s_total)
                scored.append(r)

    groups = inp.groups or {}
    ranked, picks, empty_reason = sc_mod.rank_and_pick(
        scored, groups, int(tw["max_per_group"]), int(params["max_picks"]), int(tw["min_picks"]))
    by_sym = {c["symbol"]: c for c in candidates}
    for i, r in enumerate(ranked, start=1):
        by_sym[r.symbol]["rank"] = i
    pick_rows = []
    for r in picks:
        row = by_sym[r.symbol]
        row["selected"] = True
        row["pick_reason"] = pick_reason(r)
        pick_rows.append(row)
    return TwScreenOutput(candidates, pick_rows, empty_reason, alerts)


def pick_reason(r: sc_mod.ScoreResult) -> str:
    parts = [f"量比 {round_half_up(r.r_vol, 2)}", f"振幅 {round_half_up(r.avg_range_3d * 100, 1)}%"]
    if r.f3 is not None and r.f3 > 0:
        parts.append("外資買超")
    if r.i3 is not None and r.i3 > 0:
        parts.append("投信買超")
    parts.append(f"評分 {r.s_total}")
    return "、".join(parts)
