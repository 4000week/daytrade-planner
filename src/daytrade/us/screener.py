"""US pre-market screener (spec 6.1): hard filters, catalyst, blacklist, sector cap."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal

from daytrade.calendar import local_dt
from daytrade.money import D, round_half_up
from daytrade.types import Alert, Bar, DailyBar


@dataclass
class UsSymbolInput:
    symbol: str
    name: str = ""
    quote_type: str | None = "EQUITY"
    market_cap: Decimal | None = None
    sector: str | None = None
    daily: list[DailyBar] = field(default_factory=list)     # newest first, dates < trade date
    premarket: list[Bar] = field(default_factory=list)       # bars of trade date, start < cutoff
    catalyst: str = "unavailable"                            # yes | no | unavailable
    catalyst_strong: bool = False                            # earnings / rating change
    catalyst_detail: str = ""
    ex_div_or_split: bool = False
    binary_event: bool = False
    # Pre-market volume provenance (set by the data layer). None = not provided (legacy rule applies).
    volume_source: str | None = None            # sip | sip+iex | iex | none (none = volume unknown)
    volume_covered_until: datetime | None = None  # full-market (SIP) coverage end; IEX end if IEX only
    alpaca_configured: bool | None = None       # data layer tells whether Alpaca keys are configured


@dataclass
class UsScreenOutput:
    candidates: list[dict]
    picks: list[dict]
    empty_reason: str | None
    alerts: list[Alert]
    relaxed: bool = False


def atr_pct(daily: list[DailyBar], n: int) -> Decimal | None:
    if len(daily) < n + 1:
        return None
    trs = []
    for i in range(n):
        b, prev = daily[i], daily[i + 1]
        trs.append(max(b.high - b.low, abs(b.high - prev.close), abs(b.low - prev.close)))
    return (sum(trs) / n) / daily[0].close


def compute_features(s: UsSymbolInput, trade_date: str, params: dict) -> dict:
    us = params["us"]
    f: dict = {}
    if len(s.daily) < 20:
        f["insufficient_history"] = True
        return f
    prev = s.daily[0].close
    f["prev_close"] = prev
    vols = [Decimal(b.volume or 0) for b in s.daily[:20]]
    f["adv20"] = sum(vols) / 20
    f["adv20_value"] = sum(Decimal(b.volume or 0) * b.close for b in s.daily[:20]) / 20
    f["atr_pct"] = atr_pct(s.daily, int(us["atr_days"]))
    w0, w1 = (local_dt("US", trade_date, t) for t in us["premarket_window"])
    lock = local_dt("US", trade_date, us["lock_time"])
    g0, g1 = (local_dt("US", trade_date, t) for t in us["giveback_window"])
    pm = [b for b in s.premarket if b.start < lock]
    window = [b for b in pm if w0 <= b.start < w1]
    f["premarket_vol"] = sum(b.volume for b in window)
    if s.volume_source is None:
        # legacy input without provenance: yfinance reports 0 volume for extended-hours bars,
        # so an all-zero window means unknown, not zero
        f["premarket_vol_unavailable"] = bool(window) and all(b.volume == 0 for b in window)
    else:
        # only "none" (neither Alpaca SIP nor IEX answered) is unknown; a successful SIP/IEX
        # response with no trades in the window is a real 0 (US-H6 still rejects it)
        f["premarket_vol_unavailable"] = s.volume_source == "none"
    cov = s.volume_covered_until
    f["premarket_vol_source"] = s.volume_source
    f["premarket_vol_covered_until"] = cov.astimezone(w1.tzinfo).isoformat() if cov is not None else None
    # SIP + IEX is a lower bound when full-market coverage ends before the window end; never relaxes US-H6
    f["premarket_vol_partial"] = cov is not None and cov < w1
    f["p_pre"] = pm[-1].close if pm else None
    f["premarket_change"] = (f["p_pre"] / prev - 1) if f["p_pre"] is not None else None
    upto = [b for b in pm if b.start < g1]
    gb_window = [b for b in upto if b.start >= g0]
    f["giveback"] = None
    if upto and gb_window:
        peak = max(b.high for b in upto)
        p = gb_window[-1].close
        if peak > prev:
            f["giveback"] = (peak - p) / (peak - prev)
    f["rel_premarket_vol"] = (Decimal(f["premarket_vol"]) / f["adv20"]) if f["adv20"] > 0 else Decimal(0)
    return f


def _hard_reasons(s: UsSymbolInput, f: dict, params: dict, mcap_min: Decimal) -> list[str]:
    us = params["us"]
    if f.get("insufficient_history"):
        return ["INSUFFICIENT_HISTORY"]
    r = []
    if (s.quote_type or "").upper() != "EQUITY":
        r.append("US-H1")
    if s.market_cap is None or s.market_cap < mcap_min:
        r.append("US-H2")
    if not (D(us["price_min"]) <= f["prev_close"] <= D(us["price_max"])):
        r.append("US-H3")
    if f["adv20"] < D(us["adv20_min"]) or f["adv20_value"] < D(us["adv20_value_min"]):
        r.append("US-H4")
    a = f["atr_pct"]
    if a is None or not (D(us["atr_pct_min"]) <= a <= D(us["atr_pct_max"])):
        r.append("US-H5")
    if Decimal(f["premarket_vol"]) < D(us["premarket_vol_min"]):
        r.append("US-H6")
    ch = f["premarket_change"]
    if ch is None or not (D(us["premarket_change_min"]) <= ch <= D(us["premarket_change_max"])):
        r.append("US-H7")
    return r


def _blacklist(s: UsSymbolInput, f: dict, params: dict) -> list[str]:
    r = []
    if s.binary_event:
        r.append("BLACKLIST_BINARY_EVENT")
    if f.get("giveback") is not None and f["giveback"] > D(params["us"]["giveback_max"]):
        r.append("BLACKLIST_GIVEBACK")
    if s.ex_div_or_split:
        r.append("BLACKLIST_EXDIV_SPLIT")
    return r


def screen(symbols: list[UsSymbolInput], trade_date: str, params: dict) -> UsScreenOutput:
    us = params["us"]
    alerts: list[Alert] = []
    feats = {s.symbol: compute_features(s, trade_date, params) for s in symbols}

    def run(mcap_min: Decimal):
        rows, ok = [], []
        for s in symbols:
            f = feats[s.symbol]
            reasons = _hard_reasons(s, f, params, mcap_min)
            if s.catalyst == "not_evaluated":
                reasons.append("PREFILTERED_NOT_EVALUATED")
            elif s.catalyst == "unavailable":
                reasons.append("CATALYST_DATA_UNAVAILABLE")
            elif s.catalyst != "yes":
                reasons.append("NO_CATALYST")
            reasons += _blacklist(s, f, params)
            row = {"symbol": s.symbol, "name": s.name, "passed_hard": not reasons, "reject_reasons": reasons,
                   "features": _feat_json(f, s), "score": None, "rank": None, "group_key": s.sector,
                   "selected": False, "_s": s, "_f": f}
            rows.append(row)
            if not reasons:
                ok.append(row)
        return rows, ok

    rows, ok = run(D(us["market_cap_min"]))
    relaxed = False
    if len(ok) < 2:
        rows2, ok2 = run(D(us["market_cap_relaxed"]))
        if len(ok2) > len(ok):
            rows, ok, relaxed = rows2, ok2, True
    if any("CATALYST_DATA_UNAVAILABLE" in r["reject_reasons"] for r in rows):
        alerts.append(Alert("warning", "CATALYST_DATA_UNAVAILABLE",
                            "美股催化劑資料無法判斷（新聞與財報日資料來源都無法涵蓋盤前時段），相關標的保守排除。",
                            {"symbols": [r["symbol"] for r in rows
                                         if "CATALYST_DATA_UNAVAILABLE" in r["reject_reasons"]]}))
    pm_unknown = [r["symbol"] for r in rows if r["features"].get("premarket_vol_unavailable")]
    if pm_unknown:
        by_sym = {s.symbol: s for s in symbols}
        keys_set = all(by_sym[sym].alpaca_configured for sym in pm_unknown)
        if keys_set:
            msg = (f"Alpaca 金鑰已設定，但盤前成交量資料源回報為 0 或請求失敗（SIP 與 IEX 皆無成功回應），"
                   f"US-H6 無法確認，{len(pm_unknown)} 檔保守排除；請檢查資料源狀態（可執行 providers-check）。")
        else:
            msg = (f"盤前成交量資料無法取得（資料源回報為 0），US-H6 無法確認，{len(pm_unknown)} 檔保守排除；"
                   "建議設定 Alpaca 金鑰取得盤前成交量。")
        alerts.append(Alert("warning", "PREMARKET_VOLUME_UNAVAILABLE", msg,
                            {"symbols": pm_unknown, "alpaca_configured": keys_set}))
    partial = [r for r in rows if r["features"].get("premarket_vol_partial")]
    if partial:
        until = min(r["features"]["premarket_vol_covered_until"] for r in partial)
        hhmm = datetime.fromisoformat(until).strftime("%H:%M")
        alerts.append(Alert("info", "PREMARKET_VOLUME_PARTIAL",
                            f"Alpaca 免費方案的全市場（SIP）資料延遲 15 分鐘，{len(partial)} 檔盤前量只累計到 "
                            f"{hhmm}（ET），之後僅以 IEX 即時資料補計（若可取得），為下限估計，不會放寬 US-H6 門檻。",
                            {"symbols": [r["symbol"] for r in partial], "covered_until": until,
                             "covered_until_by_symbol": {r["symbol"]: r["features"]["premarket_vol_covered_until"]
                                                         for r in partial}}))
    ok.sort(key=lambda r: (-r["_f"]["rel_premarket_vol"], 0 if r["_s"].catalyst_strong else 1, r["symbol"]))
    picks, used = [], {}
    for i, r in enumerate(ok, start=1):
        r["rank"] = i
        r["score"] = str(round_half_up(r["_f"]["rel_premarket_vol"], 6))
        sec = r["group_key"] or f"__{r['symbol']}"
        if used.get(sec, 0) >= int(us["max_per_sector"]):
            continue
        if len(picks) >= int(params["max_picks"]):
            continue
        used[sec] = used.get(sec, 0) + 1
        r["selected"] = True
        f = r["_f"]
        r["pick_reason"] = (f"盤前漲幅 {round_half_up(f['premarket_change'] * 100, 1)}%、"
                            f"盤前相對量 {round_half_up(f['rel_premarket_vol'] * 100, 1)}%、"
                            f"催化劑：{r['_s'].catalyst_detail or '有'}")
        if relaxed:
            r["pick_reason"] += "（市值門檻放寬至 50 億美元）"
        picks.append(r)
    for r in rows:
        r.pop("_s", None)
        r.pop("_f", None)
    empty = None if len(picks) >= int(us["min_picks"]) else "EMPTY_DAY_NO_CANDIDATE"
    return UsScreenOutput(rows, picks if not empty else [], empty, alerts, relaxed)


def _feat_json(f: dict, s: UsSymbolInput) -> dict:
    out = {}
    for k, v in f.items():
        out[k] = str(round_half_up(v, 6)) if isinstance(v, Decimal) else v
    out.update(market_cap=None if s.market_cap is None else str(s.market_cap), sector=s.sector,
               catalyst=s.catalyst, catalyst_detail=s.catalyst_detail)
    return out
