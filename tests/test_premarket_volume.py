"""盤前成交量資料層：Alpaca SIP（延遲 15 分鐘）→ IEX 補尾段 → yfinance 只補價格；警示文案。
全部使用假資料，不連線真實網路。"""
from datetime import datetime, timedelta
from decimal import Decimal as D

import pytest
from fakes import us_symbol

from daytrade import calendar as cal
from daytrade import config as cfg
from daytrade.providers.alpaca import AlpacaDataProvider, SipUnavailable
from daytrade.providers.base import ProviderError
from daytrade.providers.service import LiveMarketData
from daytrade.types import Bar
from daytrade.us.screener import compute_features
from daytrade.us.screener import screen as us_screen

DAY = "2026-12-01"
KEY_ID, SECRET = "fake-alpaca-id-123", "fake-alpaca-secret-456"


def et(hhmm: str) -> datetime:
    return cal.local_dt("US", DAY, hhmm)


def row(hhmm: str, v: int, price: float = 102.0) -> dict:
    t = et(hhmm).astimezone(cal.NEW_YORK)
    return {"t": t.isoformat(), "o": price, "h": price, "l": price, "c": price, "v": v}


class FeedHttp:
    """Fake HttpClient: per-feed responses; an Exception value simulates an HTTP failure."""

    def __init__(self, by_feed: dict):
        self.by_feed = by_feed
        self.calls = []
        self.last_status = None
        self.last_body = ""

    def get_json(self, url, params=None, headers=None):
        self.calls.append(dict(params))
        val = self.by_feed[params["feed"]]
        if isinstance(val, tuple):  # (status, body) failure
            self.last_status, self.last_body = val
            raise ProviderError(f"GET {url} failed: HTTP {val[0]}")
        self.last_status, self.last_body = 200, ""
        end = datetime.fromisoformat(params["end"])
        return {"bars": [r for r in val if datetime.fromisoformat(r["t"]) <= end]}


class FakeYFPre:
    def __init__(self, bars=None, fail=False):
        self.bars = bars or []
        self.fail = fail
        self.calls = 0

    def intraday(self, market, symbol, d, interval="1m", prepost=False):
        self.calls += 1
        if self.fail:
            raise ProviderError("yfinance down")
        return list(self.bars)


SIP_403 = (403, '{"message":"subscription does not permit querying recent SIP data"}')


def provider(http, now_et: str | None = None, keys=True):
    clock = (lambda: et(now_et).astimezone(cal.NEW_YORK)) if now_et else None
    return AlpacaDataProvider(KEY_ID if keys else "", SECRET if keys else "", http=http, clock=clock)


# ------------------------------------------------------------------ Alpaca provider
def test_sip_end_is_clamped_to_now_minus_16_minutes_with_fake_clock():
    http = FeedHttp({"sip": [row("08:50", 10), row("09:03", 20), row("09:04", 30)]})
    p = provider(http, now_et="09:20")
    bars, end = p.intraday_window("AAPL", DAY, feed="sip", end=et("09:20"))
    assert end == et("09:04")
    assert http.calls[0]["feed"] == "sip"
    assert datetime.fromisoformat(http.calls[0]["end"]) == et("09:04")
    assert [b.volume for b in bars] == [10, 20]  # bar starting at 09:04 is not a complete covered minute
    # end already older than now-16min: no clamp
    _, end2 = provider(FeedHttp({"sip": []}), now_et="12:00").intraday_window("AAPL", DAY, feed="sip",
                                                                            end=et("09:20"))
    assert end2 == et("09:20")


def test_sip_clamp_uses_injected_clock_not_job_time():
    p = provider(FeedHttp({"sip": []}), now_et="08:30")
    assert p.sip_end(et("09:20")) == et("08:14")
    # IEX is never clamped
    http = FeedHttp({"iex": [row("09:19", 5)]})
    bars, end = provider(http, now_et="08:30").intraday_window("AAPL", DAY, feed="iex", end=et("09:20"))
    assert end == et("09:20") and [b.volume for b in bars] == [5] and http.calls[0]["feed"] == "iex"


def test_feed_parameter_is_sent_and_default_stays_iex():
    http = FeedHttp({"iex": [], "sip": []})
    p = provider(http, now_et="20:00")
    p.intraday("AAPL", DAY)
    p.intraday("AAPL", DAY, feed="sip")
    assert [c["feed"] for c in http.calls] == ["iex", "sip"]
    with pytest.raises(ValueError):
        p.intraday("AAPL", DAY, feed="otc")


def test_sip_403_recent_data_raises_sip_unavailable_without_secrets():
    http = FeedHttp({"sip": SIP_403})
    with pytest.raises(SipUnavailable) as ei:
        provider(http, now_et="09:20").intraday("AAPL", DAY, feed="sip", end=et("09:20"))
    assert KEY_ID not in str(ei.value) and SECRET not in str(ei.value)
    # other errors stay plain ProviderError
    http2 = FeedHttp({"sip": (500, "boom")})
    with pytest.raises(ProviderError) as ei2:
        provider(http2, now_et="09:20").intraday("AAPL", DAY, feed="sip", end=et("09:20"))
    assert not isinstance(ei2.value, SipUnavailable)


def test_status_text_mentions_sip_delay_and_lower_bound():
    st = provider(FeedHttp({})).status()
    assert st == "已啟用（SIP 延遲 15 分鐘＋IEX 即時；盤前量為下限）"
    svc = LiveMarketData(alpaca=provider(FeedHttp({})), yfp=FakeYFPre())
    assert svc.provider_status()["alpaca"] == st


# ------------------------------------------------------------------ merge in LiveMarketData
def svc_for(http, now_et, yf=None, keys=True):
    return LiveMarketData(alpaca=provider(http, now_et, keys=keys), yfp=yf or FakeYFPre())


def test_merge_sip_then_iex_tail_then_yfinance_price_without_double_count():
    http = FeedHttp({
        "sip": [row("09:00", 1000, 101), row("09:03", 2000, 101.5)],
        # 09:00 overlaps SIP coverage (must be ignored); 09:05 and 09:10 are the tail
        "iex": [row("09:00", 7, 99), row("09:05", 30, 102), row("09:10", 40, 102.5)],
    })
    yf = FakeYFPre([Bar(et("09:03"), D(1), D(1), D(1), D(1), 999), Bar(et("09:18"), D("103"), D("103"), D("103"),
                                                                       D("103"), 555),
                    Bar(et("09:20"), D(9), D(9), D(9), D(9), 1)])
    svc = svc_for(http, "09:20", yf)
    pm = svc._premarket_data("AAPL", DAY, et("09:20"))
    assert pm.volume_source == "sip+iex" and pm.volume_covered_until == et("09:04")
    by = {b.start: b for b in pm.bars}
    assert by[et("09:00")].volume == 1000 and by[et("09:00")].close == D("101")    # SIP beats IEX
    assert by[et("09:03")].volume == 2000                                          # SIP beats yfinance
    assert by[et("09:05")].volume == 30 and by[et("09:10")].volume == 40           # IEX tail
    assert by[et("09:18")].volume == 0 and by[et("09:18")].close == D("103")       # yfinance: price only
    assert et("09:20") not in by                                                   # look-ahead guard
    assert sum(b.volume for b in pm.bars) == 3070
    assert [c["feed"] for c in http.calls] == ["sip", "iex"]
    # cached per (symbol, date, cutoff)
    svc._premarket_data("AAPL", DAY, et("09:20"))
    assert len(http.calls) == 2


def test_sip_full_coverage_skips_iex():
    http = FeedHttp({"sip": [row("09:10", 100)], "iex": [row("09:10", 1)]})
    pm = svc_for(http, "12:00")._premarket_data("AAPL", DAY, et("09:20"))
    assert pm.volume_source == "sip" and pm.volume_covered_until == et("09:20")
    assert [c["feed"] for c in http.calls] == ["sip"]


def test_sip_403_falls_back_to_iex():
    http = FeedHttp({"sip": SIP_403, "iex": [row("09:00", 250)]})
    svc = svc_for(http, "09:20")
    pm = svc._premarket_data("AAPL", DAY, et("09:20"))
    assert pm.volume_source == "iex" and pm.volume_covered_until == et("09:20")
    assert sum(b.volume for b in pm.bars) == 250
    assert any("改用 IEX" in line for line in svc.log)
    assert all(KEY_ID not in line and SECRET not in line for line in svc.log)


def test_both_alpaca_feeds_fail_source_none_and_yfinance_volume_ignored():
    http = FeedHttp({"sip": (500, "x"), "iex": (500, "x")})
    yf = FakeYFPre([Bar(et("09:00"), D(102), D(102), D(102), D(102), 12345)])
    pm = svc_for(http, "09:20", yf)._premarket_data("AAPL", DAY, et("09:20"))
    assert pm.volume_source == "none" and pm.volume_covered_until is None
    assert [b.volume for b in pm.bars] == [0]


def test_alpaca_disabled_uses_yfinance_only_source_none():
    http = FeedHttp({})
    pm = svc_for(http, "09:20", FakeYFPre([Bar(et("09:00"), D(1), D(1), D(1), D(1), 0)]),
                 keys=False)._premarket_data("AAPL", DAY, et("09:20"))
    assert pm.volume_source == "none" and http.calls == []


# ------------------------------------------------------------------ screener features
def _sym(source, covered=None, volume=5000, configured=True, sym="AAA"):
    s = us_symbol(sym, DAY)
    s.premarket = [Bar(b.start, b.open, b.high, b.low, b.close, volume) for b in s.premarket]
    s.volume_source, s.volume_covered_until, s.alpaca_configured = source, covered, configured
    return s


def test_yfinance_only_all_zero_is_unavailable():
    params = cfg.default_params("US")
    f = compute_features(_sym("none", volume=0), DAY, params)
    assert f["premarket_vol_unavailable"] is True and f["premarket_vol_source"] == "none"
    legacy = _sym(None, volume=0)  # legacy input without provenance keeps the old rule
    assert compute_features(legacy, DAY, params)["premarket_vol_unavailable"] is True


def test_sip_success_without_trades_is_known_zero_not_unavailable():
    params = cfg.default_params("US")
    s = _sym("sip", covered=et("09:20"), volume=0)
    f = compute_features(s, DAY, params)
    assert f["premarket_vol"] == 0 and f["premarket_vol_unavailable"] is False
    assert f["premarket_vol_partial"] is False
    out = us_screen([s], DAY, params)
    assert "US-H6" in out.candidates[0]["reject_reasons"]
    assert not any(a.code == "PREMARKET_VOLUME_UNAVAILABLE" for a in out.alerts)
    feats = out.candidates[0]["features"]
    assert feats["premarket_vol_source"] == "sip" and feats["premarket_vol_covered_until"] == et("09:20").isoformat()


def test_unavailable_alert_without_alpaca_keys_suggests_setting_keys():
    out = us_screen([_sym("none", volume=0, configured=False)], DAY, cfg.default_params("US"))
    a = next(a for a in out.alerts if a.code == "PREMARKET_VOLUME_UNAVAILABLE")
    assert a.severity == "warning" and "建議設定 Alpaca 金鑰" in a.message
    assert a.context["symbols"] == ["AAA"] and a.context["alpaca_configured"] is False


def test_unavailable_alert_with_alpaca_keys_does_not_ask_to_set_keys():
    out = us_screen([_sym("none", volume=0, configured=True)], DAY, cfg.default_params("US"))
    a = next(a for a in out.alerts if a.code == "PREMARKET_VOLUME_UNAVAILABLE")
    assert a.severity == "warning"
    assert "設定 Alpaca 金鑰" not in a.message and "建議設定" not in a.message
    assert "Alpaca 金鑰已設定" in a.message and "請檢查資料源狀態" in a.message
    assert "回報為 0 或請求失敗" in a.message


def test_partial_alert_when_sip_coverage_ends_before_window_end():
    params = cfg.default_params("US")
    s1 = _sym("sip+iex", covered=et("09:04"), sym="AAA")
    s2 = _sym("sip+iex", covered=et("09:05"), sym="BBB")
    s3 = _sym("sip", covered=et("09:20"), sym="CCC")
    out = us_screen([s1, s2, s3], DAY, params)
    a = next(a for a in out.alerts if a.code == "PREMARKET_VOLUME_PARTIAL")
    assert a.severity == "info"
    assert "延遲 15 分鐘" in a.message and "09:04（ET）" in a.message and "下限" in a.message
    assert "不會放寬 US-H6 門檻" in a.message
    assert a.context["symbols"] == ["AAA", "BBB"] and a.context["covered_until"] == et("09:04").isoformat()
    feats = {c["symbol"]: c["features"] for c in out.candidates}
    assert feats["AAA"]["premarket_vol_partial"] is True and feats["CCC"]["premarket_vol_partial"] is False
    assert not any(a.code == "PREMARKET_VOLUME_UNAVAILABLE" for a in out.alerts)
    assert params["us"]["premarket_vol_min"] == cfg.default_params("US")["us"]["premarket_vol_min"]


def test_partial_alert_is_idempotent_by_alert_id(tmp_path):
    from daytrade import alerts
    from daytrade.db import store
    conn = store.connect(tmp_path / "t.sqlite3")
    store.init_db(conn, start_trade_date=DAY, now=datetime(2026, 12, 1, 7, tzinfo=cal.TAIPEI))
    out = us_screen([_sym("sip+iex", covered=et("09:04"))], DAY, cfg.default_params("US"))
    a = next(a for a in out.alerts if a.code == "PREMARKET_VOLUME_PARTIAL")
    now = et("09:21")
    queued = conn.execute("SELECT COUNT(*) FROM notification_outbox").fetchone()[0]
    assert alerts.raise_alert(conn, now, "US", DAY, a.severity, a.code, a.message, a.context)
    assert not alerts.raise_alert(conn, now, "US", DAY, a.severity, a.code, a.message, a.context)
    ids = [r[0] for r in conn.execute("SELECT alert_id FROM alert WHERE code='PREMARKET_VOLUME_PARTIAL'")]
    assert ids == [f"PREMARKET_VOLUME_PARTIAL:US:{DAY}:"]
    # info alerts are never pushed
    assert conn.execute("SELECT COUNT(*) FROM notification_outbox").fetchone()[0] == queued


# ------------------------------------------------------------------ regression 2026-12-01 AAPL
def test_regression_aapl_2026_12_01_uses_sip_volume_not_iex():
    """實測：AAPL 08:45–09:15 ET 全市場 SIP 59,597 股、IEX 只有 250 股。"""
    sip_rows, iex_rows = [], []
    t, i = et("08:45"), 0
    per_min = [1986] * 29 + [59_597 - 1986 * 29]  # 30 minutes summing to 59,597
    while t < et("09:15"):
        sip_rows.append(row(t.strftime("%H:%M"), per_min[i]))
        i += 1
        t += timedelta(minutes=1)
    for hhmm, v in (("08:50", 100), ("09:01", 150)):
        iex_rows.append(row(hhmm, v))
    http = FeedHttp({"sip": sip_rows, "iex": iex_rows})
    svc = svc_for(http, "18:00")  # evaluated well after the window: SIP fully available
    params = cfg.default_params("US")
    cutoff = et(params["us"]["lock_time"])
    pmd = svc._premarket_data("AAPL", DAY, cutoff)
    s = us_symbol("AAPL", DAY)
    s.premarket, s.volume_source, s.volume_covered_until = pmd.bars, pmd.volume_source, pmd.volume_covered_until
    s.alpaca_configured = True
    f = compute_features(s, DAY, params)
    assert f["premarket_vol"] == 59_597 and f["premarket_vol"] != 250
    assert f["premarket_vol_source"] == "sip" and f["premarket_vol_unavailable"] is False
    assert f["premarket_vol_partial"] is False
    # still below the unchanged 100,000-share US-H6 threshold -> rejected for the right reason
    out = us_screen([s], DAY, params)
    assert "US-H6" in out.candidates[0]["reject_reasons"]
    assert not any(a.code == "PREMARKET_VOLUME_UNAVAILABLE" for a in out.alerts)
