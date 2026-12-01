from decimal import Decimal as D

import pytest
from conftest import tw_history

from daytrade import config as cfg
from daytrade.tw import scoring as sc
from daytrade.tw.screener import TwScreenInput, screen
from daytrade.types import DailyBar

P = cfg.default_params("TW")
SC = cfg.tw_scoring_decimals(P)
W = SC["weights"]


def test_A24_case_A_strong_standard():
    """input-tw-scoring 7: case A -> 32 / 30 / 30 / total 92.0000."""
    assert sc.score_volume(D("1.6"), W["volume_momentum"], SC["volume"]) == D("32.0000")
    assert sc.score_range(D("0.045"), W["range_fitness"], SC["range"]) == D("30.0000")
    ti = SC["trend_and_inst"]
    trend = ti["ma_short_points"] + ti["ma_long_points"] + sc.inst_points(5, 5, ti)
    assert trend == D("30.0")
    assert sc.r4(D("32.0000") + D("30.0000") + trend) == D("92.0000")


def test_A24_case_B_low_volume_overheated():
    """case B -> 10 / 12 / 13 (10+0+3) / total 35.0000."""
    assert sc.score_volume(D("1.0"), W["volume_momentum"], SC["volume"]) == D("10.0000")
    assert sc.score_range(D("0.065"), W["range_fitness"], SC["range"]) == D("12.0000")
    inst = sc.inst_points(-1_000_000, 200_000, SC["trend_and_inst"])
    assert inst == D("3.0")
    assert sc.r4(D("10") + D("12") + D("10") + D("0") + inst) == D("35.0000")


def test_A24_case_C_capped_volume_lower_range_both_sell():
    """case C -> 40 / 12 / 20 (10+10+0) / total 72.0000."""
    assert sc.score_volume(D("2.5"), W["volume_momentum"], SC["volume"]) == D("40.0000")
    assert sc.score_range(D("0.025"), W["range_fitness"], SC["range"]) == D("12.0000")
    assert sc.inst_points(0, -5, SC["trend_and_inst"]) == D("0.0")
    assert sc.r4(D("40") + D("12") + D("20")) == D("72.0000")


def _hist_for(r_vol: str, a3: str, above5: bool, above20: bool) -> list[DailyBar]:
    """Build d1..d21 history reproducing given R_vol / avg range / MA position."""
    base = 100
    vol = 10_000_000
    # MAV5 includes d1: v1 / ((v1 + 4v)/5) = r  -> v1 = 4 r v / (5 - r)
    r = D(r_vol)
    v1 = int(4 * r * vol / (5 - r))
    rng = D(a3) * base
    out = []
    for i in range(21):
        c = D(base)
        if i == 0:
            c = D("101") if above5 else D("99")
        elif i < 5:
            c = D("100")
        elif not above20:
            c = D("110")
        v = v1 if i == 0 else vol
        prevc = D(base)
        out.append(DailyBar(f"2026-11-{30 - i:02d}", c, c + rng / 2, c - rng / 2, c, v, c * v))
    # ranges use prev close: make prev closes 100 for d2..d4
    return out


@pytest.mark.parametrize("case,r_vol,a3,a5,a20,inst,exp", [
    ("A", "1.6", "0.045", True, True, [(1, 1), (1, 1), (1, 1)], ("32.0000", "30.0000", "30.0000", "92.0000")),
    ("B", "1.0", "0.065", True, False, [(-1_000_000, 200_000), (0, 0), (0, 0)], ("10.0000", "12.0000", "13.0000", "35.0000")),
    ("C", "2.5", "0.025", True, True, [(-1, -1), (0, 0), (0, 0)], ("40.0000", "12.0000", "20.0000", "72.0000")),
])
def test_A24_score_symbol_cases(case, r_vol, a3, a5, a20, inst, exp):
    h = _hist_for(r_vol, a3, a5, a20)
    res = sc.score_symbol("2330", h, inst, SC)
    assert res.excluded is None
    assert (str(res.s_vol), str(res.s_range), str(res.s_trend_inst), str(res.s_total)) == exp


def test_boundary_vol_ratio_1_2_not_penalised():
    assert sc.score_volume(D("1.2"), W["volume_momentum"], SC["volume"]) == D("24.0000")
    assert sc.score_volume(D("1.1999"), W["volume_momentum"], SC["volume"]) == D("11.9990")
    assert sc.score_range(D("0.075"), W["range_fitness"], SC["range"]) == D("0.0000")


def test_A24_exclusion_insufficient_history_and_invalid_ohlc():
    h = tw_history(days=19)
    assert sc.score_symbol("1234", h, [], SC).excluded == sc.EXCLUDED_INSUFFICIENT_HISTORY
    h = tw_history()
    h[2] = DailyBar(h[2].date, D("100"), D("99"), D("101"), D("100"), 10, D("1000"))  # H < L
    assert sc.score_symbol("1234", h, [], SC).excluded == sc.EXCLUDED_INVALID_OHLC
    h = tw_history()
    h[3] = DailyBar(h[3].date, D("1"), D("1"), D("1"), D("0"), 10, D("0"))  # C_d4 <= 0
    assert sc.score_symbol("1234", h, [], SC).excluded == sc.EXCLUDED_INVALID_OHLC
    h = tw_history()
    h[1] = DailyBar(h[1].date, D("100"), D("101"), D("99"), D("100"), None, None)  # missing volume
    assert sc.score_symbol("1234", h, [], SC).excluded == sc.EXCLUDED_INSUFFICIENT_HISTORY


def test_A24_t86_missing_degraded_inst_zero():
    h = _hist_for("1.6", "0.045", True, True)
    res = sc.score_symbol("2330", h, None, SC)
    assert res.s_inst == D("0.0000") and sc.T86_MISSING_DEGRADED in res.flags
    assert res.s_total == D("82.0000")


def test_A24_tie_breaker_order():
    mk = lambda s, tot, val, rv: sc.ScoreResult(s, s_total=D(tot), avg_value_3d=D(val), r_vol=D(rv))  # noqa: E731
    rs = [mk("2330", "80", "100", "1.5"), mk("2317", "80", "100", "1.5"), mk("2454", "80", "200", "1.0"),
          mk("1101", "80", "100", "1.6"), mk("9999", "90", "1", "1")]
    ranked, picks, empty = sc.rank_and_pick(rs, {}, 2, 3, 2)
    assert [r.symbol for r in ranked] == ["9999", "2454", "1101", "2317", "2330"]
    assert [r.symbol for r in picks] == ["9999", "2454", "1101"] and empty is None


def test_group_cap_and_insufficient_picks():
    mk = lambda s, tot: sc.ScoreResult(s, s_total=D(tot), avg_value_3d=D(1), r_vol=D(1))  # noqa: E731
    rs = [mk("1001", "90"), mk("1002", "89"), mk("1003", "88"), mk("2001", "50")]
    groups = {"1001": "24", "1002": "24", "1003": "24", "2001": "01"}
    _, picks, _ = sc.rank_and_pick(rs, groups, 2, 3, 2)
    assert [p.symbol for p in picks] == ["1001", "1002", "2001"]
    _, picks, empty = sc.rank_and_pick([mk("1001", "90")], groups, 2, 3, 2)
    assert picks == [] and empty == sc.EMPTY_DAY_INSUFFICIENT_PICKS


def _inp(history, **kw):
    syms = set(history)
    d = dict(trade_date="2026-12-02", history=history, names={s: f"股{s}" for s in syms}, daytrade_set=syms,
             groups={s: s[:2] for s in syms}, t86={"a": {}, "b": {}, "c": {}}, t86_dates=["a", "b", "c"])
    d.update(kw)
    return TwScreenInput(**d)


def test_screener_hard_filters():
    good = tw_history()
    hist = {"1101": good, "1102": tw_history(close="25"), "1103": tw_history(vol_shares=1_000_000),
            "1104": tw_history(rng="1"), "0050": good, "1105": good, "1106": good, "1107": good}
    out = screen(_inp(hist, punish_set={"1105"}, notice_set={"1106"}, exright_set={"1107"},
                      daytrade_set={"1101", "1102", "1103", "1104", "1105", "1106", "1107", "0050"}), P)
    by = {c["symbol"]: c for c in out.candidates}
    assert "0050" not in by  # ETF never enters
    assert by["1101"]["passed_hard"]
    assert "TW-H3" in by["1102"]["reject_reasons"] and "TW-H4" in by["1103"]["reject_reasons"]
    assert "TW-H5" in by["1104"]["reject_reasons"]
    for s in ("1105", "1106", "1107"):
        assert "TW-H2" in by[s]["reject_reasons"]
    assert out.empty_reason == sc.EMPTY_DAY_INSUFFICIENT_PICKS  # only one passes


def test_screener_ky_and_not_daytrade():
    hist = {"1101": tw_history(), "1201": tw_history()}
    out = screen(_inp(hist, names={"1101": "測試-KY", "1201": "測試"}, daytrade_set={"1101"}), P)
    by = {c["symbol"]: c for c in out.candidates}
    assert "TW-H2" in by["1101"]["reject_reasons"] and "TW-H1" in by["1201"]["reject_reasons"]


def test_screener_list_missing_means_empty_day_critical():
    out = screen(_inp({"1101": tw_history()}, daytrade_set=None), P)
    assert out.empty_reason == "DATA_MISSING_DAILY" and out.picks == []
    assert out.alerts[0].severity == "critical" and out.alerts[0].code == "DATA_MISSING_DAILY"
    out = screen(_inp({"1101": tw_history()}, punish_set=None), P)
    assert out.empty_reason == "DATA_MISSING_DAILY"


def test_A24_screener_t86_missing_still_scores_with_warning():
    hist = {s: tw_history() for s in ("1101", "1201", "1301")}
    out = screen(_inp(hist, t86=None), P)
    assert len(out.picks) == 3
    assert any(a.code == "T86_MISSING_DEGRADED" and a.severity == "warning" for a in out.alerts)
    # symbol absent from a valid T86 is filled with 0 (no warning)
    out2 = screen(_inp(hist), P)
    assert not any(a.code == "T86_MISSING_DEGRADED" for a in out2.alerts)
    assert out2.picks[0]["features"]["foreign_net_3d"] == 0


def test_limit_up_previous_day_excluded():
    h = tw_history(closes=["110", "100"])  # d1 closed at limit up vs d2 close 100
    out = screen(_inp({"1101": h}), P)
    assert "TW-H5" in out.candidates[0]["reject_reasons"]


def test_config_weights_validation():
    p = cfg.default_params("TW")
    cfg.validate(p)
    assert p["tw"]["score_weights"] == p["tw"]["scoring"]["weights"]
    p["tw"]["scoring"]["weights"]["volume_momentum"] = "0.50"
    with pytest.raises(cfg.ConfigError):
        cfg.validate(p)
    p = cfg.default_params("TW")
    p["tw"]["scoring"]["volume"]["ratio_cap"] = 2.0
    with pytest.raises(cfg.ConfigError):
        cfg.validate(p)


def test_params_json_numbers_are_strings():
    s = cfg.dumps(cfg.default_params("TW"))
    back = cfg.loads(s)
    assert back["tw"]["scoring"]["weights"]["volume_momentum"] == "0.40"
    assert back["tw"]["scoring"]["rounding_mode"] == "ROUND_HALF_UP"
    assert isinstance(cfg.tw_scoring_decimals(back)["range"]["sweet_min"], D)


def test_us_premarket_volume_zero_reported_as_unavailable():
    from fakes import us_symbol
    from daytrade.types import Bar
    from daytrade.us.screener import screen as us_screen
    s = us_symbol("AAA", "2026-12-01")
    s.premarket = [Bar(b.start, b.open, b.high, b.low, b.close, 0) for b in s.premarket]
    out = us_screen([s], "2026-12-01", cfg.default_params("US"))
    assert "US-H6" in out.candidates[0]["reject_reasons"] and out.picks == []
    assert any(a.code == "PREMARKET_VOLUME_UNAVAILABLE" for a in out.alerts)
    s2 = us_symbol("BBB", "2026-12-01")
    s2.catalyst = "not_evaluated"
    out2 = us_screen([s2], "2026-12-01", cfg.default_params("US"))
    assert "PREFILTERED_NOT_EVALUATED" in out2.candidates[0]["reject_reasons"]
    assert not any(a.code == "CATALYST_DATA_UNAVAILABLE" for a in out2.alerts)
