"""TW 1m completeness judged by TWSE official volume (spec 7.4.3)."""
import json
from datetime import datetime, timedelta
from decimal import Decimal as D

from conftest import session_bars
from fakes import make_ctx, run_day, set_tw_day
from test_providers import FakeHttp, mi

from daytrade import alerts, calendar as cal, cli, config as cfg, jobs
from daytrade import reconciler as rc
from daytrade.db import store
from daytrade.providers.alpaca import AlpacaDataProvider
from daytrade.providers.base import ProviderError
from daytrade.providers.finnhub import FinnhubProvider
from daytrade.providers.fugle import FugleProvider
from daytrade.providers.service import LiveMarketData
from daytrade.providers.twse import TwseProvider
from daytrade.types import Bar, TwVolumeReference

DAY = "2026-12-03"
TW_RULES = rc.MarketRules.from_params(cfg.default_params("TW"))
US_RULES = rc.MarketRules.from_params(cfg.default_params("US"))
FUGLE = {"1m": "fugle", "5m": "fugle"}


def order():
    return rc.OrderSpec("TW", DAY, D("99.5"), D("100.5"), D("100"), False, D("90"))


def off(close="100"):
    return rc.OfficialDaily(D("100"), D("100"), D("100"), D(close))


def bars_with(lots=10, drop=(), n=270, interval=1, extra=()):
    """Flat 100 bars (volume in lots, like Fugle) minus the dropped minute indexes."""
    out = [Bar(b.start, b.open, b.high, b.low, b.close, lots)
           for i, b in enumerate(session_bars("TW", DAY, "100", n=n, interval=interval)) if i not in set(drop)]
    return sorted(out + list(extra), key=lambda b: b.start)


def thin_stock_bars():
    """234 bars: 12 gaps of 3 minutes without any trade (no bar), like 1504 on 12/03."""
    drop = [s + k for s in range(20, 260, 20) for k in range(3)]
    b = bars_with(drop=drop)
    assert len(b) == 234
    return b


def ref(regular=None, raw=None):
    return TwVolumeReference(raw, regular, {})


# ---------------------------------------------------------------- reconciler


def test_minutes_without_trades_are_not_missing():
    bars = thin_stock_bars()   # 234 x 10 lots = 2,340,000 shares
    r = rc.reconcile(order(), {"1m": bars}, off(), TW_RULES, FUGLE, ref(regular=2_340_000, raw=2_400_000))
    assert r.bar_source == "1m" and rc.FALLBACK_5M not in r.flags
    assert r.warnings == []
    assert r.notes["completeness"] == "volume_match_regular"
    assert r.notes["bars_1m"] == 234 and r.notes["max_gap_minutes"] == 3 and r.notes["bar_volume_lots"] == 2340


def test_first_version_mi_index_raw_only_matches():
    r = rc.reconcile(order(), {"1m": thin_stock_bars()}, off(), TW_RULES, FUGLE, ref(raw=2_345_000))
    assert r.bar_source == "1m" and r.warnings == []
    assert r.notes["completeness"] == "volume_match_raw"


def test_volume_short_by_7pct_is_really_missing():
    b5 = bars_with(lots=50, n=54, interval=5)
    r = rc.reconcile(order(), {"1m": thin_stock_bars(), "5m": b5}, off(), TW_RULES, FUGLE,
                     ref(regular=2_516_000, raw=2_600_000))
    assert r.bar_source == "5m" and rc.FALLBACK_5M in r.flags
    codes = [w[0] for w in r.warnings]
    assert "DATA_MISSING_1M" in codes and "BAR_COUNT_LOW" not in codes
    detail = dict(r.warnings)["DATA_MISSING_1M"]
    assert "1 分 K 合計 2,340 張" in detail and "官方一般交易 2,516 張" in detail and "差 7.0%" in detail
    assert r.notes["completeness"] == "verified_missing"


def test_bars_above_raw_volume_are_not_accepted():
    # matches the (wrong, too small) regular figure but exceeds the raw total -> not complete
    r = rc.reconcile(order(), {"1m": thin_stock_bars()}, off(), TW_RULES, FUGLE,
                     ref(regular=2_340_000, raw=2_000_000))
    assert r.bar_source != "1m" and "還多" in dict(r.warnings)["DATA_MISSING_1M"]


def test_gap_longer_than_15_minutes_is_missing_even_if_volume_matches():
    bars = bars_with(drop=range(100, 116))           # 16 minutes without bars
    total = len(bars) * 10 * 1000
    r = rc.reconcile(order(), {"1m": bars}, off(), TW_RULES, FUGLE, ref(regular=total))
    assert r.bar_source != "1m"
    assert "16 分鐘" in dict(r.warnings)["DATA_MISSING_1M"]
    ok = rc.reconcile(order(), {"1m": bars_with(drop=range(100, 115))}, off(), TW_RULES, FUGLE,
                      ref(regular=255 * 10 * 1000))
    assert ok.bar_source == "1m" and ok.notes["max_gap_minutes"] == 15


def test_close_mismatch_is_missing():
    r = rc.reconcile(order(), {"1m": thin_stock_bars()}, off(close="101"), TW_RULES, FUGLE, ref(regular=2_340_000))
    assert r.bar_source != "1m"
    assert "官方收盤 101" in dict(r.warnings)["DATA_MISSING_1M"]


def test_closing_auction_bar_counts_and_after_hours_bar_does_not():
    t1330 = datetime.fromisoformat(f"{DAY}T13:30:00+08:00")
    auction = Bar(t1330, D("101"), D("101"), D("101"), D("101"), 100)
    after = Bar(t1330 + timedelta(hours=1), D("101"), D("101"), D("101"), D("101"), 4)   # 14:30 fixed price
    bars = thin_stock_bars() + [auction, after]
    r = rc.reconcile(order(), {"1m": bars}, off(close="101"), TW_RULES, FUGLE, ref(regular=2_440_000))
    assert r.bar_source == "1m" and r.notes["bar_volume_lots"] == 2440


def test_thin_stock_5m_under_52_bars_but_volume_matches_uses_5m_not_daily():
    b5 = bars_with(lots=60, n=40, interval=5)        # 40 bars x 60 lots = 2,400 lots
    r = rc.reconcile(order(), {"1m": [], "5m": b5}, off(), TW_RULES, FUGLE, ref(regular=2_400_000))
    assert r.bar_source == "5m" and rc.FALLBACK_DAILY not in r.flags
    assert r.notes["completeness_5m"] == "volume_match_regular"
    # 5m volume does not match and too few bars -> daily (unchanged rule)
    r2 = rc.reconcile(order(), {"1m": [], "5m": b5}, off(), TW_RULES, FUGLE, ref(regular=3_000_000))
    assert r2.bar_source == "daily"


def test_no_official_volume_falls_back_to_bar_count_warning_only():
    b5 = bars_with(lots=50, n=54, interval=5)
    for providers, vref in ((FUGLE, None), ({"1m": "yfinance", "5m": "yfinance"}, ref(regular=2_340_000)),
                            (FUGLE, ref())):
        r = rc.reconcile(order(), {"1m": thin_stock_bars(), "5m": b5}, off(), TW_RULES, providers, vref)
        assert r.bar_source == "5m"
        codes = [w[0] for w in r.warnings]
        assert codes == ["BAR_COUNT_LOW"]
        assert "無法取得官方成交量，暫以根數判定" in r.warnings[0][1]
        assert r.notes["completeness"] == "bar_count_fallback"
    full = rc.reconcile(order(), {"1m": bars_with()}, off(), TW_RULES, FUGLE, None)
    assert full.bar_source == "1m" and full.warnings == []


def test_us_keeps_370_bar_rule():
    bars = session_bars("US", DAY, "100", n=300)
    r = rc.reconcile(rc.OrderSpec("US", DAY, D("99"), D("101"), D("100")), {"1m": bars},
                     rc.OfficialDaily(D("100"), D("100"), D("100"), D("100")), US_RULES, {"1m": "fugle"},
                     ref(regular=300_000))
    assert r.bar_source == "daily"
    assert [w[0] for w in r.warnings] == ["BAR_COUNT_LOW", "DATA_MISSING_1M"]


def test_rules_read_new_params_with_defaults_for_old_configs():
    p = cfg.default_params("TW")
    del p["tw"]["volume_match_tolerance"], p["tw"]["max_gap_minutes_1m"]
    r = rc.MarketRules.from_params(p)
    assert r.volume_match_tolerance == D("0.005") and r.max_gap_minutes_1m == 15


# ---------------------------------------------------------------- jobs


def _fugle_day(fd, d, syms):
    set_tw_day(fd, d, syms)
    for s in syms:
        fd.providers[("TW", s, d, "1m")] = "fugle"
        fd.providers[("TW", s, d, "5m")] = "fugle"


def _alert_ids(ctx, code):
    return [r[0] for r in ctx.conn.execute("SELECT alert_id FROM alert WHERE code=? ORDER BY alert_id", (code,))]


def test_jobs_same_symbol_missing_two_days_raises_streak(tmp_path):
    ctx, clock = make_ctx(tmp_path)
    for d in ("2026-12-02", "2026-12-03"):
        _fugle_day(ctx.data, d, ["1101", "1201"])
        ctx.data.volume_refs[("1101", d)] = ref(regular=200_000_000)            # bars: 270,000 lots -> mismatch
        ctx.data.volume_refs[("1201", d)] = ref(regular=270_000_000)            # matches
        run_day(ctx, clock, "TW", d)
    assert _alert_ids(ctx, "DATA_MISSING_1M") == ["DATA_MISSING_1M:TW:2026-12-02:1101",
                                                  "DATA_MISSING_1M:TW:2026-12-03:1101"]
    rows = ctx.conn.execute("SELECT alert_id, severity, message FROM alert WHERE code='DATA_MISSING_1M_STREAK'").fetchall()
    assert [(r[0], r[1]) for r in rows] == [("DATA_MISSING_1M_STREAK:TW:2026-12-03:1101", "critical")]
    assert "1101" in rows[0][2]
    note = json.loads(ctx.conn.execute(
        "SELECT review_note FROM sim_fill WHERE order_id='TW:2026-12-03:1201' AND is_current=1").fetchone()[0])
    assert note["completeness"]["completeness"] == "volume_match_regular"
    assert note["completeness"]["volume_ref"]["regular"] == 270_000_000
    assert ctx.conn.execute("SELECT COUNT(*) FROM raw_source_snapshot WHERE dataset='tw_volume_reference:1201'"
                            " AND as_of='2026-12-03'").fetchone()[0] == 1


def test_jobs_different_symbols_missing_on_different_days_no_streak(tmp_path):
    ctx, clock = make_ctx(tmp_path)
    for d, bad in (("2026-12-02", "1101"), ("2026-12-03", "1201")):
        _fugle_day(ctx.data, d, ["1101", "1201"])
        for s in ("1101", "1201"):
            ctx.data.volume_refs[(s, d)] = ref(regular=200_000_000 if s == bad else 270_000_000)
        run_day(ctx, clock, "TW", d)
    assert len(_alert_ids(ctx, "DATA_MISSING_1M")) == 2
    assert _alert_ids(ctx, "DATA_MISSING_1M_STREAK") == []


def test_jobs_verified_missing_fetches_spare_5m_even_with_270_bars(tmp_path):
    ctx, clock = make_ctx(tmp_path)
    d = "2026-12-02"
    _fugle_day(ctx.data, d, ["1101", "1201"])
    ctx.data.volume_refs[("1101", d)] = ref(regular=200_000_000)
    b5 = [Bar(b.start, b.open, b.high, b.low, b.close, 3_703) for b in session_bars("TW", d, "100", interval=5)]
    ctx.data.bars[("TW", "1101", d, "5m")] = b5                                 # 54 x 3,703 lots = 199,962 lots
    run_day(ctx, clock, "TW", d)
    f = ctx.conn.execute("SELECT bar_source, flags FROM sim_fill WHERE order_id=?", (f"TW:{d}:1101",)).fetchone()
    assert f["bar_source"] == "5m" and "FALLBACK_5M" in json.loads(f["flags"])


def test_jobs_no_official_volume_only_bar_count_warning(tmp_path):
    ctx, clock = make_ctx(tmp_path)
    for d in ("2026-12-02", "2026-12-03"):
        _fugle_day(ctx.data, d, ["1101", "1201"])
        drop = {s + k for s in range(20, 260, 20) for k in range(3)}
        ctx.data.bars[("TW", "1101", d, "1m")] = [b for i, b in enumerate(ctx.data.bars[("TW", "1101", d, "1m")])
                                                 if i not in drop]
        ctx.data.bars[("TW", "1101", d, "5m")] = session_bars("TW", d, "100", interval=5)
        run_day(ctx, clock, "TW", d)
    assert _alert_ids(ctx, "DATA_MISSING_1M") == [] and _alert_ids(ctx, "DATA_MISSING_1M_STREAK") == []
    assert _alert_ids(ctx, "BAR_COUNT_LOW") == ["BAR_COUNT_LOW:TW:2026-12-02:1101", "BAR_COUNT_LOW:TW:2026-12-03:1101"]
    assert ctx.conn.execute("SELECT COUNT(*) FROM alert WHERE code IN ('BAR_COUNT_LOW','DATA_MISSING_1M',"
                            "'DATA_MISSING_1M_STREAK') AND severity='critical'").fetchone()[0] == 0
    msg = ctx.conn.execute("SELECT message FROM alert WHERE code='BAR_COUNT_LOW'").fetchone()[0]
    assert "無法取得官方成交量，暫以根數判定" in msg


def test_resolve_alert_sets_fields_and_audit(tmp_path):
    ctx, clock = make_ctx(tmp_path)
    now = datetime(2026, 12, 4, 16, tzinfo=cal.TAIPEI)
    with store.transaction(ctx.conn):
        alerts.raise_alert(ctx.conn, now, "TW", "2026-12-03", "warning", "DATA_MISSING_1M", "x", {"symbol": "2492"},
                           key="2492", push=False)
    aid = "DATA_MISSING_1M:TW:2026-12-03:2492"
    alerts.resolve_alert(ctx.conn, aid, "中肯", "依官方成交量重新對帳，1 分 K 完整", now)
    row = ctx.conn.execute("SELECT * FROM alert WHERE alert_id=?", (aid,)).fetchone()
    assert row["resolved_by"] == "中肯" and row["resolved_at"].startswith("2026-12-04T16:00")
    c = json.loads(row["context_json"])
    assert c["symbol"] == "2492" and c["resolution_note"] == "依官方成交量重新對帳，1 分 K 完整"
    au = ctx.conn.execute("SELECT * FROM audit_log WHERE entity='alert' AND entity_key=?", (aid,)).fetchone()
    assert au["action"] == "resolve" and au["actor"] == "中肯"
    assert aid not in [a["alert_id"] for a in alerts.open_alerts(ctx.conn)]
    db = ctx.db_path
    assert cli.main(["--db", db, "resolve-alert", "--alert-id", "nope", "--by", "x"]) == 1


def test_force_rerun_reconcile_updates_result_and_job_run(tmp_path):
    ctx, clock = make_ctx(tmp_path)
    d = "2026-12-02"
    _fugle_day(ctx.data, d, ["1101", "1201"])
    ctx.data.volume_refs[("1101", d)] = ref(regular=200_000_000)                 # judged missing at first
    run_day(ctx, clock, "TW", d)
    assert ctx.conn.execute("SELECT bar_source FROM sim_fill WHERE order_id=? AND is_current=1",
                            (f"TW:{d}:1101",)).fetchone()[0] == "daily"
    ctx.data.volume_refs[("1101", d)] = ref(regular=270_000_000)                 # complete version published
    clock["t"] = cal.local_dt("TW", d, "16:00")
    assert jobs.run_job(ctx, "TW", d, "reconcile") == "done"                      # unchanged without force
    assert jobs.run_job(ctx, "TW", d, "reconcile", force=True) == "succeeded"
    f = ctx.conn.execute("SELECT revision, bar_source, flags FROM sim_fill WHERE order_id=? AND is_current=1",
                         (f"TW:{d}:1101",)).fetchone()
    assert f["revision"] == 2 and f["bar_source"] == "1m" and "DATA_REVISED" not in json.loads(f["flags"])
    jr = ctx.conn.execute("SELECT status, attempt FROM job_run WHERE job_key=?", (f"TW:{d}:reconcile",)).fetchone()
    assert jr["status"] == "succeeded" and jr["attempt"] == 2
    # forcing again with identical data is idempotent: no new revision
    assert jobs.run_job(ctx, "TW", d, "reconcile", force=True) == "succeeded"
    assert ctx.conn.execute("SELECT COUNT(*) FROM sim_fill WHERE order_id=?", (f"TW:{d}:1101",)).fetchone()[0] == 2


def test_cli_reconcile_rerun_backs_up_first(tmp_path, monkeypatch, capsys):
    ctx, clock = make_ctx(tmp_path)
    d = "2026-12-02"
    _fugle_day(ctx.data, d, ["1101", "1201"])
    run_day(ctx, clock, "TW", d)
    monkeypatch.setattr(cli, "_market_data", lambda conn: ctx.data)
    monkeypatch.setattr(cli, "_now", lambda: datetime(2026, 12, 4, 16, tzinfo=cal.TAIPEI))
    args = ["--db", ctx.db_path, "reconcile", "--market", "TW", "--date", d, "--notifier", "console"]
    assert cli.main(args) == 0
    assert '"status": "done"' in capsys.readouterr().out
    assert cli.main(args + ["--rerun"]) == 0
    out = capsys.readouterr().out
    assert "已先備份資料庫" in out and '"status": "succeeded"' in out
    assert list((tmp_path / "backups").glob("t-*.sqlite3"))


# ---------------------------------------------------------------- providers


def _twse(routes, today="2026-12-10", raw=None):
    return TwseProvider(http=FakeHttp(routes), today=today, raw=raw)


BFIAUU = {"stat": "OK", "fields": ["證券代號", "證券名稱", "交易別", "成交價", "成交股數", "成交金額"],
          "data": [["2883", "開發金", "配對", "17.5", "4,000,000", "70,000,000"],
                   ["2883", "開發金", "配對", "17.6", "466,000", "8,201,600"],
                   ["2330", "台積電", "配對", "1000", "1,000", "1,000,000"]]}
BFT41U = {"stat": "OK", "tables": [{"fields": ["證券代號", "證券名稱", "成交數量", "成交筆數", "成交金額"],
                                    "data": [["2883", "開發金", "29", "10", "507,500"],
                                             ["1504", "東元", "4", "2", "180,000"]]}]}
TWTC7U = {"stat": "OK", "fields": ["證券代號", "證券名稱", "成交股數", "成交筆數"],
          "data": [["2883", "開發金", "148,536", "300"], ["1504", "東元", "47,251", "80"]]}
TWT53U = {"stat": "OK", "fields": ["證券代號", "證券名稱", "成交股數"],
          "data": [["2883", "開發金", "4,408"], ["1504", "東元", "1,192"]]}
NOT_YET = {"stat": "很抱歉，沒有符合條件的資料!"}
MI = mi("", [["2883", "開發金", "35,618,944", "1", "1", "17.5", "17.6", "17.4", "17.5"],
             ["1504", "東元", "4,282,443", "1", "1", "45", "46", "44", "45"]])


def test_twse_volume_breakdown_parsing():
    p = _twse({"BFIAUU": {"*": BFIAUU}, "BFT41U": {"*": BFT41U}, "TWTC7U": {"*": TWTC7U},
               "TWT53U": {"*": NOT_YET}})
    assert p.block_trade_shares(DAY) == {"2883": 4_466_000, "2330": 1_000}      # rows summed, commas removed
    assert p.after_hours_fixed_shares(DAY) == {"2883": 29_000, "1504": 4_000}   # lots x 1000
    assert p.odd_lot_intraday_shares(DAY)["2883"] == 148_536
    assert p.odd_lot_after_hours_shares(DAY) is None                             # not yet published, not 0


def _svc(p):
    return LiveMarketData(twse=p, yfp=object(), fugle=FugleProvider(""), finnhub=FinnhubProvider(""),
                          alpaca=AlpacaDataProvider("", ""))


def test_service_volume_reference_matches_official_breakdown():
    svc = _svc(_twse({"MI_INDEX": {"*": MI}, "BFIAUU": {"*": BFIAUU}, "BFT41U": {"*": BFT41U},
                      "TWTC7U": {"*": TWTC7U}, "TWT53U": {"*": TWT53U}}))
    r = svc.tw_volume_reference("2883", DAY)
    assert r.raw == 35_618_944 and r.regular == 30_971_000
    r2 = svc.tw_volume_reference("1504", DAY)                                     # not in BFIAUU -> 0
    assert r2.regular == 4_230_000 and r2.parts["block"] == 0


def test_service_volume_reference_partial_and_failures():
    svc = _svc(_twse({"MI_INDEX": {"*": MI}, "BFIAUU": {"*": BFIAUU}, "BFT41U": {"*": BFT41U},
                      "TWTC7U": {"*": NOT_YET}, "TWT53U": {"*": ProviderError("timeout")}}))
    r = svc.tw_volume_reference("1504", DAY)
    assert r.raw == 4_282_443 and r.regular is None and r.parts["odd_lot_intraday"] is None
    assert any("odd_lot_after_hours" in x for x in svc.log)
    bad = _svc(_twse({"MI_INDEX": {"*": ProviderError("down")}}))
    assert bad.tw_volume_reference("1504", DAY) is None and bad.log


def test_cached_not_yet_published_answer_is_fetched_again():
    class Raw:
        def __init__(self):
            self.rows = {("twse", "TWT53U", DAY): NOT_YET}

        def get(self, prov, ds, as_of):
            return self.rows.get((prov, ds, as_of))

        def put(self, prov, ds, as_of, payload):
            self.rows[(prov, ds, as_of)] = payload

    raw = Raw()
    p = _twse({"TWT53U": {"*": TWT53U}}, raw=raw)
    assert p.odd_lot_after_hours_shares(DAY)["1504"] == 1_192
    assert raw.rows[("twse", "TWT53U", DAY)] == TWT53U


# ---------------------------------------------------------------- 2026-12-04 fixes


def test_published_empty_table_means_all_zero():
    empty = {"stat": "OK", "fields": ["證券代號", "證券名稱", "交易別", "成交價", "成交股數", "成交金額"], "data": []}
    empty_tables = {"stat": "OK", "tables": [{"fields": ["證券代號", "證券名稱", "成交數量"], "data": []}]}
    no_fields = {"stat": "OK", "data": []}
    p = _twse({"BFIAUU": {"*": empty}, "BFT41U": {"*": empty_tables}, "TWTC7U": {"*": no_fields},
               "TWT53U": {"*": ["not", "a", "dict"]}})
    assert p.block_trade_shares(DAY) == {}           # no block trade that day: published, every symbol = 0
    assert p.after_hours_fixed_shares(DAY) == {}
    assert p.odd_lot_intraday_shares(DAY) is None     # no fields -> not yet published
    assert p.odd_lot_after_hours_shares(DAY) is None  # not a dict -> not yet published
    svc = _svc(_twse({"MI_INDEX": {"*": MI}, "BFIAUU": {"*": empty}, "BFT41U": {"*": BFT41U},
                      "TWTC7U": {"*": TWTC7U}, "TWT53U": {"*": TWT53U}}))
    r = svc.tw_volume_reference("1504", DAY)
    assert r.parts["block"] == 0 and r.regular == 4_230_000


def test_raw_only_mismatch_is_undetermined_not_missing():
    # like 1504 on 12/04: raw MI_INDEX already the complete version, 1m differs by ~2%
    bars = thin_stock_bars()                          # 2,340 lots
    raw = int(2_340_000 * D("1.0207"))
    b5 = bars_with(lots=50, n=54, interval=5)
    r = rc.reconcile(order(), {"1m": bars, "5m": b5}, off(), TW_RULES, FUGLE, ref(raw=raw))
    assert [w[0] for w in r.warnings] == ["BAR_COUNT_LOW"]
    assert "官方一般交易量尚未齊全，暫以根數判定" in r.warnings[0][1]
    assert r.bar_source == "5m" and r.notes["completeness"] == "bar_count_fallback"
    assert "volume_undetermined" in r.notes
    # enough bars -> 1m directly, no warning
    r2 = rc.reconcile(order(), {"1m": bars_with(lots=10)}, off(), TW_RULES, FUGLE, ref(raw=2_754_000))
    assert r2.bar_source == "1m" and r2.warnings == []


def test_raw_only_mismatch_with_definite_close_or_gap_problem_is_missing():
    r = rc.reconcile(order(), {"1m": bars_with(lots=10)}, off(close="101"), TW_RULES, FUGLE, ref(raw=2_754_000))
    detail = dict(r.warnings)["DATA_MISSING_1M"]
    assert "官方收盤 101" in detail and "張" not in detail   # undetermined volume is not a reason
    gap = bars_with(lots=10, drop=range(100, 120))
    r2 = rc.reconcile(order(), {"1m": gap}, off(), TW_RULES, FUGLE, ref(raw=2_754_000))
    assert "20 分鐘" in dict(r2.warnings)["DATA_MISSING_1M"]


def test_raw_only_but_bars_exceed_raw_is_missing():
    r = rc.reconcile(order(), {"1m": bars_with(lots=10)}, off(), TW_RULES, FUGLE, ref(raw=2_600_000))
    assert "還多" in dict(r.warnings)["DATA_MISSING_1M"]


def test_regular_available_and_neither_matches_is_missing():
    r = rc.reconcile(order(), {"1m": thin_stock_bars()}, off(), TW_RULES, FUGLE,
                     ref(regular=2_400_000, raw=2_450_000))
    assert r.bar_source != "1m"
    codes = [w[0] for w in r.warnings]
    assert "DATA_MISSING_1M" in codes and "BAR_COUNT_LOW" not in codes
    assert "官方一般交易 2,400 張" in dict(r.warnings)["DATA_MISSING_1M"]


def test_5m_raw_only_mismatch_falls_back_to_bar_count():
    b5 = bars_with(lots=60, n=40, interval=5)        # 2,400 lots, under 52 bars
    r = rc.reconcile(order(), {"1m": [], "5m": b5}, off(), TW_RULES, FUGLE, ref(raw=2_460_000))
    assert r.bar_source == "daily" and r.notes["completeness_5m"] == "volume_undetermined"
    r2 = rc.reconcile(order(), {"1m": [], "5m": bars_with(lots=50, n=54, interval=5)}, off(), TW_RULES, FUGLE,
                      ref(raw=2_760_000))
    assert r2.bar_source == "5m" and not any(w[0] == "DATA_MISSING_1M" and "張" in w[1] for w in r2.warnings)
