"""strategy_config defaults, Decimal loading, validation and versioning.

All numeric parameters are stored as strings in params_json and read back as
Decimal to avoid float artefacts.
"""
from __future__ import annotations

import copy
import json
from decimal import Decimal
from typing import Any

SCHEMA_VERSION = "phase1-v1"

US_SEED_UNIVERSE = [
    # Large-cap seed universe (yfinance has no full premarket scanner).
    "AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "META", "TSLA", "AVGO", "AMD", "NFLX",
    "ORCL", "CRM", "ADBE", "INTC", "QCOM", "MU", "AMAT", "LRCX", "PANW", "UBER",
    "JPM", "BAC", "WFC", "GS", "MS", "C", "V", "MA", "PYPL", "XOM",
    "CVX", "COP", "SLB", "OXY", "PFE", "MRK", "ABBV", "LLY", "UNH", "CVS",
    "WMT", "COST", "TGT", "HD", "LOW", "NKE", "SBUX", "MCD", "DIS", "BA",
    "CAT", "DE", "GE", "F", "GM", "PLTR", "SHOP", "SNOW", "COIN", "SMCI",
]

TW_SCORING = {
    "weights": {
        "volume_momentum": "0.40",
        "range_fitness": "0.30",
        "trend_and_inst": "0.30",
    },
    "volume": {
        "mav_days": 5,
        "ratio_cap": "2.0",
        "ratio_threshold": "1.2",
        "below_threshold_penalty": "0.5",
    },
    "range": {
        "avg_days": 3,
        "sweet_min": "0.040",
        "sweet_max": "0.050",
        "max_distance": "0.025",
    },
    "trend_and_inst": {
        "ma_short_days": 5,
        "ma_long_days": 20,
        "ma_short_points": "10.0",
        "ma_long_points": "10.0",
        "inst_lookback_days": 3,
        "inst_both_buy_points": "10.0",
        "inst_one_buy_net_pos_points": "7.0",
        "inst_one_buy_net_nonpos_points": "3.0",
        "inst_none_buy_points": "0.0",
    },
    "precision_decimals": 4,
    "rounding_mode": "ROUND_HALF_UP",
}

COMMON_DEFAULTS = {
    "strict_penetration": True,
    "close_mismatch_threshold": "0.005",
    "fallback_daily_alert_ratio": "0.05",
    "checkpoints": {"first": [20, 40, 60], "repeat_every_after_last": 20},
    "gate": {
        "p1_total_return_gt": "0",
        "p2_avg_trade_return_gte": "0.0015",
        "p3_profit_factor_gte": "1.3",
        "p4_mdd_lt": "0.10",
        "p5_worst_day_gte": "-0.04",
        "p6_left_tail_lte": "4",
        "p6_reference_only": True,
        "f1_total_return_lte": "0",
        "f2_profit_factor_lt": "1.0",
        "f3_mdd_gt": "0.15",
        "fail_check_from_day": 40,
        "pass_check_from_day": 60,
        "early_mdd_gt": "0.15",
        "early_worst_day_lt": "-0.04",
        "early_neg_streak_days": 5,
        "early_weekly_anomaly_count": 2,
    },
}

TW_DEFAULTS: dict[str, Any] = {
    "schema": SCHEMA_VERSION,
    "market": "TW",
    "currency": "TWD",
    "initial_capital": "1000000",
    "min_picks": 2,
    "max_picks": 3,
    "max_position_ratio": "0.5",
    "min_bar_count": 260,
    **copy.deepcopy(COMMON_DEFAULTS),
    "tw": {
        "min_picks": 2,
        "price_min": "30",
        "price_max": "300",
        "avg_vol_3d_min_lots": "5000",
        "vol_1d_min_lots": "3000",
        "avg_value_3d_min": "300000000",
        "range_3d_min": "0.025",
        "range_3d_max": "0.075",
        "history_days_required": 20,
        "score_weights": {"volume_momentum": "0.40", "range_fitness": "0.30", "trend_and_inst": "0.30"},
        "scoring": copy.deepcopy(TW_SCORING),
        "max_per_group": 2,
        "buy_mode": "A",
        "buy_discount": "0.005",
        "target_multiplier": "1.01",
        "lot_size": 1000,
        "fee_rate": "0.001425",
        "fee_discount": "0.3",
        "fee_min": "20",
        "daytrade_tax_rate": "0.0015",
        "daytrade_tax_until": "2027-12-31",
        "normal_tax_rate": "0.003",
        "min_roundtrip_cost_rate": "0.0040",
        "session_open": "09:00",
        "buy_scan_start": "09:01",
        "buy_scan_end": "13:24",
        "sell_scan_end": "13:24",
        "session_close": "13:30",
        "limit_pct": "0.10",
        # 1m completeness vs TWSE official volume (spec 7.4.3); read with .get() so older
        # strategy_config versions without these keys keep working
        "volume_match_tolerance": "0.005",
        "max_gap_minutes_1m": 15,
    },
}

US_DEFAULTS: dict[str, Any] = {
    "schema": SCHEMA_VERSION,
    "market": "US",
    "currency": "USD",
    "initial_capital": "30000",
    "min_picks": 1,
    "max_picks": 3,
    "max_position_ratio": "0.5",
    "min_bar_count": 370,
    "data_gap_ratio_threshold": "0.05",
    **copy.deepcopy(COMMON_DEFAULTS),
    "us": {
        "min_picks": 1,
        "seed_universe": list(US_SEED_UNIVERSE),
        "market_cap_min": "10000000000",
        "market_cap_relaxed": "5000000000",
        "price_min": "20",
        "price_max": "500",
        "adv20_min": "2000000",
        "adv20_value_min": "100000000",
        "atr_days": 14,
        "atr_pct_min": "0.018",
        "atr_pct_max": "0.055",
        "premarket_window": ["08:45", "09:15"],
        "premarket_vol_min": "100000",
        "premarket_change_min": "0.008",
        "premarket_change_max": "0.045",
        "giveback_window": ["09:00", "09:15"],
        "giveback_max": "0.5",
        "lock_time": "09:20",
        "max_per_sector": 1,
        "trade_half_days": False,
        "buy_multiplier": "0.998",
        "target_multiplier": "1.01",
        "qty_buffer": "1.001",
        "cost_mode": "standard",
        "reg_fee_rate": "0.00003",
        "moc_slippage_rate": "0.0005",
        "ibkr_per_share": "0.005",
        "ibkr_min": "1.00",
        "flat_rate": "0.0003",
        "min_roundtrip_cost_rate": "0.0015",
        "catalyst_bonus_enabled": False,
        "catalyst_keywords": [
            "beats", "beat estimates", "raises guidance", "raised guidance", "upgrade",
            "upgraded", "price target raised", "raises price target", "record revenue",
            "partnership", "acquisition", "approval", "buyback", "contract",
        ],
        "session_open": "09:30",
        "session_last_bar": "15:59",
        "session_close": "16:00",
    },
}


class ConfigError(ValueError):
    pass


def default_params(market: str) -> dict:
    if market == "TW":
        return copy.deepcopy(TW_DEFAULTS)
    if market == "US":
        return copy.deepcopy(US_DEFAULTS)
    raise ConfigError(f"unknown market {market}")


def get(params: dict, path: str, default: Any = None) -> Any:
    cur: Any = params
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return default
        cur = cur[part]
    return cur


def dec(params: dict, path: str) -> Decimal:
    v = get(params, path)
    if v is None:
        raise ConfigError(f"missing parameter {path}")
    if isinstance(v, float):
        raise ConfigError(f"parameter {path} must be stored as string, not float")
    return Decimal(str(v))


def validate(params: dict) -> None:
    """Startup validation. Raises ConfigError."""
    market = params.get("market")
    if market not in ("TW", "US"):
        raise ConfigError("market must be TW or US")
    _no_floats(params, "")
    if dec(params, "max_position_ratio") <= 0 or dec(params, "max_position_ratio") > 1:
        raise ConfigError("max_position_ratio out of range")
    if market == "TW":
        w = get(params, "tw.scoring.weights")
        total = sum(Decimal(str(v)) for v in w.values())
        if total != Decimal("1.00"):
            raise ConfigError(f"tw.scoring.weights must sum to 1.00 (got {total})")
        sw = get(params, "tw.score_weights")
        if {k: Decimal(str(v)) for k, v in sw.items()} != {k: Decimal(str(v)) for k, v in w.items()}:
            raise ConfigError("tw.score_weights must equal tw.scoring.weights")
        if get(params, "tw.scoring.rounding_mode") != "ROUND_HALF_UP":
            raise ConfigError("tw.scoring.rounding_mode must be ROUND_HALF_UP")
        if get(params, "tw.buy_mode") not in ("A", "B"):
            raise ConfigError("tw.buy_mode must be A or B")
        if int(get(params, "tw.min_picks")) != int(params["min_picks"]):
            raise ConfigError("tw.min_picks mismatch")
    else:
        if get(params, "us.cost_mode") not in ("standard", "ibkr_pro", "flat"):
            raise ConfigError("us.cost_mode invalid")
        if int(get(params, "us.min_picks")) != int(params["min_picks"]):
            raise ConfigError("us.min_picks mismatch")


def _no_floats(obj: Any, path: str) -> None:
    if isinstance(obj, float):
        raise ConfigError(f"float value at {path}; store numbers as strings")
    if isinstance(obj, dict):
        for k, v in obj.items():
            _no_floats(v, f"{path}.{k}" if path else k)
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            _no_floats(v, f"{path}[{i}]")


def dumps(params: dict) -> str:
    return json.dumps(params, ensure_ascii=False, sort_keys=True)


def loads(s: str) -> dict:
    # parse_float=str guarantees no float enters our params even if someone wrote numbers
    return json.loads(s, parse_float=lambda x: x)


def tw_scoring_decimals(params: dict) -> dict:
    """Return tw.scoring with every numeric string converted to Decimal."""
    def conv(o):
        if isinstance(o, dict):
            return {k: conv(v) for k, v in o.items()}
        if isinstance(o, str):
            try:
                return Decimal(o)
            except Exception:
                return o
        return o
    sc = copy.deepcopy(get(params, "tw.scoring"))
    out = conv(sc)
    out["rounding_mode"] = sc["rounding_mode"]
    return out
