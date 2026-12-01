from decimal import Decimal as D

from daytrade import config as cfg
from daytrade import stats as st

P = cfg.default_params("TW")


def _days(rets, start_eq=100_000_000):
    out, eq = [], start_eq
    for i, r in enumerate(rets, start=1):
        if r is None:
            out.append({"trade_date": f"2026-01-{i:02d}" if i < 32 else f"2026-02-{i - 31:02d}", "status": "no_trade",
                        "equity_close_x100": eq, "daily_return_pct": "0", "net_pnl_x100": 0, "filled_count": 0,
                        "picks_count": 0, "allocation_ratio": None, "day_index": i})
            continue
        net = int(eq * D(r))
        eq += net
        out.append({"trade_date": f"2026-{1 + (i - 1) // 28:02d}-{1 + (i - 1) % 28:02d}", "status": "settled",
                    "equity_close_x100": eq, "daily_return_pct": str(D(r)), "net_pnl_x100": net,
                    "filled_count": 2, "picks_count": 2, "allocation_ratio": "0.5", "day_index": i})
    return out


def _fills(days):
    out = []
    for d in days:
        if d["status"] != "settled":
            continue
        n = d["net_pnl_x100"]
        out.append({"trade_date": d["trade_date"], "fill_status": "TAKE_PROFIT" if n > 0 else "CLOSE_OUT",
                    "net_pnl_x100": n, "net_return_pct": str(D(d["daily_return_pct"]) * 2), "flags": []})
    return out


def test_A25_checkpoints_and_no_end_date():
    assert st.next_checkpoint(1, P) == 20 and st.next_checkpoint(20, P) == 40
    assert st.next_checkpoint(59, P) == 60 and st.next_checkpoint(60, P) == 80
    assert st.next_checkpoint(81, P) == 100 and st.next_checkpoint(1000, P) == 1020
    assert st.is_checkpoint(40, P) and st.is_checkpoint(120, P) and not st.is_checkpoint(61, P)


def test_A25_P6_reference_only_does_not_affect_gate_status():
    """P6 cancelled as a pass condition: computed and stored with reference_only, ignored for gate."""
    rets = ["0.004"] * 60 + ["-0.03"] * 3  # left tail ratio large; P1–P5 ok? worst day -3% > -4%
    days = _days(rets)
    fills = _fills(days)
    s = st.compute_stats(days, fills, 100_000_000)
    assert s["left_tail_ratio"] > 4
    status, detail, _ = st.evaluate_gate(s, 63, P, days, fills, days[-1]["trade_date"])
    assert detail["pass_lines"]["P6"]["reference_only"] is True
    assert detail["pass_lines"]["P6"]["ok"] is False
    assert detail["pass_all_p1_p5"] is True
    assert status == "pass"


def test_A25_fail_and_early_warning_never_stop_system():
    rets = ["-0.01"] * 45
    days = _days(rets)
    fills = _fills(days)
    s = st.compute_stats(days, fills, 100_000_000)
    status, detail, early = st.evaluate_gate(s, 45, P, days, fills, days[-1]["trade_date"])
    assert status == "fail" and detail["stops_system"] is False and detail["run_mode"] == "indefinite"
    assert any(w["code"] == "NEG_STREAK_5" for w in early)
    days2 = _days(["-0.01"] * 6)
    s2 = st.compute_stats(days2, _fills(days2), 100_000_000)
    status2, _, early2 = st.evaluate_gate(s2, 6, P, days2, _fills(days2), days2[-1]["trade_date"])
    assert status2 == "early_warning" and early2


def test_A25_adjust_between_lines_after_day_60():
    rets = (["0.003", "-0.0025"] * 35)
    days = _days(rets)
    fills = _fills(days)
    s = st.compute_stats(days, fills, 100_000_000)
    status, d, _ = st.evaluate_gate(s, 70, P, days, fills, days[-1]["trade_date"])
    assert status == "adjust" and d["next_checkpoint"] == 80


def test_metric_definitions():
    days = _days(["0.01", None, "-0.02", "0.005"])
    fills = _fills(days)
    s = st.compute_stats(days, fills, 100_000_000)
    assert s["trades_filled"] == 3 and s["trades_take_profit"] == 2
    assert s["hit_rate"] == D(2) / 3
    assert s["no_trade_days"] == 1
    assert s["worst_day"] == D("-0.02")        # no-trade days excluded from P5
    assert s["max_drawdown"] == D(2020000) / D(101000000)
    pos = sum(f["net_pnl_x100"] for f in fills if f["net_pnl_x100"] > 0)
    neg = -sum(f["net_pnl_x100"] for f in fills if f["net_pnl_x100"] < 0)
    assert s["profit_factor"] == D(pos) / D(neg)


def test_data_gap_ratio_and_half_position_days():
    fills = [{"trade_date": "2026-01-02", "fill_status": "NO_FILL", "net_pnl_x100": 0, "flags": ["FALLBACK_5M"]},
             {"trade_date": "2026-01-02", "fill_status": "CLOSE_OUT", "net_pnl_x100": -1, "net_return_pct": "-0.001",
              "flags": ["CLOSE_MISMATCH"]},
             {"trade_date": "2026-01-02", "fill_status": "TAKE_PROFIT", "net_pnl_x100": 5, "net_return_pct": "0.005",
              "flags": []},
             {"trade_date": "2026-01-02", "fill_status": "SKIPPED_ZERO_QTY", "net_pnl_x100": 0, "flags": []}]
    days = [{"trade_date": "2026-01-02", "status": "settled", "equity_close_x100": 3_000_004,
             "daily_return_pct": "0.000001", "net_pnl_x100": 4, "filled_count": 2, "picks_count": 1,
             "allocation_ratio": "0.5"}]
    s = st.compute_stats(days, fills, 3_000_000)
    assert s["data_gap_ratio"] == D(2) / D(3)
    assert s["half_position_days"] == 1
