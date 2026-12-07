from datetime import datetime
from decimal import Decimal as D

import pandas as pd
import pytest

from daytrade import calendar as cal
from daytrade.providers.alpaca import AlpacaDataProvider
from daytrade.providers.base import ProviderError, bars_before, daily_before
from daytrade.providers.finnhub import FinnhubProvider
from daytrade.providers.fugle import FugleProvider
from daytrade.providers.service import LiveMarketData
from daytrade.providers.twse import TwseProvider, roc_to_iso
from daytrade.providers.yf import YFinanceProvider
from daytrade.types import Bar, DailyBar


class FakeHttp:
    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def get_json(self, url, params=None, headers=None):
        self.calls.append((url, params))
        for key, val in self.routes.items():
            if key in url and (params is None or "date" not in (params or {}) or
                               params.get("date") in val or "*" in val):
                v = val.get(params.get("date") if params and "date" in params else "*", val.get("*"))
                if isinstance(v, Exception):
                    raise v
                return v
        raise ProviderError("no route")


def mi(date8, rows):
    return {"stat": "OK", "tables": [{"fields": ["證券代號", "證券名稱", "成交股數", "成交筆數", "成交金額", "開盤價",
                                                  "最高價", "最低價", "收盤價"], "data": rows}]}


def test_roc_dates():
    assert roc_to_iso("115/11/25") == "2026-11-25"
    assert roc_to_iso("115年12月08日") == "2026-12-08"
    assert roc_to_iso("1151201") == "2026-12-01"


def test_twse_history_is_lookahead_safe_and_parses():
    days = {}
    d = cal.prev_trading_day("TW", "2026-12-03")
    for i in range(25):
        days[d.isoformat().replace("-", "")] = mi("", [["2330", "台積電", "1,000,000", "1", "100,000,000", "100.00",
                                                     "101.00", "99.00", f"{100 + i}.00"]])
        d = cal.prev_trading_day("TW", d)
    days["20261203"] = mi("", [["2330", "台積電", "1", "1", "1", "1", "1", "1", "999.00"]])  # future
    http = FakeHttp({"MI_INDEX": days})
    p = TwseProvider(http=http, today="2026-12-10")
    hist, names, used = p.history("2026-12-03", 21)
    assert used[0] == "2026-12-02" and len(used) == 21
    assert all(b.date < "2026-12-03" for b in hist["2330"])
    assert hist["2330"][0].close == D("100.00") and names["2330"] == "台積電"
    assert hist["2330"][0].volume == 1_000_000 and hist["2330"][0].value == D("100000000")


def test_twse_t86_sums_foreign_parts():
    data = {"stat": "OK", "fields": ["證券代號", "證券名稱", "外陸資買賣超股數(不含外資自營商)", "外資自營商買賣超股數",
                                     "投信買賣超股數"], "data": [["2330", "台積電", "1,000", "-200", "50"]]}
    p = TwseProvider(http=FakeHttp({"T86": {"*": data}}), today="2026-12-10")
    assert p.t86("2026-12-01") == {"2330": (800, 50)}


def test_twse_missing_is_none_not_exception():
    p = TwseProvider(http=FakeHttp({"T86": {"*": {"stat": "很抱歉，沒有符合條件的資料!"}}}), today="2026-12-10")
    assert p.t86("2026-12-01") is None


def test_service_degrades_when_twse_fails():
    p = TwseProvider(http=FakeHttp({}), today="2026-12-10")
    slept = []
    svc = LiveMarketData(twse=p, yfp=object(), fugle=FugleProvider(""), finnhub=FinnhubProvider(""),
                         alpaca=AlpacaDataProvider("", ""), sleep=slept.append)
    inp = svc.tw_screen_input("2026-12-03", cal.local_dt("TW", "2026-12-03", "08:30"), {})
    assert inp.daytrade_set is None and inp.history == {}
    assert slept == [5.0, 15.0]  # 3 history attempts, no snapshot, early return


def test_lookahead_guards():
    bars = [Bar(cal.local_dt("US", "2026-12-01", "09:19"), D(1), D(1), D(1), D(1)),
            Bar(cal.local_dt("US", "2026-12-01", "09:20"), D(2), D(2), D(2), D(2))]
    assert len(bars_before(bars, cal.local_dt("US", "2026-12-01", "09:20"))) == 1
    db = [DailyBar("2026-12-01", D(1), D(1), D(1), D(1)), DailyBar("2026-11-30", D(1), D(1), D(1), D(1))]
    assert [b.date for b in daily_before(db, "2026-12-01")] == ["2026-11-30"]


def test_adapters_disabled_without_keys():
    assert not FugleProvider("").is_enabled() and "未啟用" in FugleProvider("").status()
    assert not FinnhubProvider("").is_enabled()
    assert not AlpacaDataProvider("", "").is_enabled()
    with pytest.raises(ProviderError):
        FugleProvider("").candles("2330", "2026-12-01")
    assert "data.alpaca.markets" in __import__("daytrade.providers.alpaca", fromlist=["x"]).DATA_BASE


class FakeTicker:
    def __init__(self, df):
        self.df = df

    def history(self, **kw):
        return self.df


class FakeYF:
    def __init__(self, df):
        self.df = df

    def Ticker(self, sym):  # noqa: N802
        return FakeTicker(self.df)


def test_yfinance_normalises_to_local_bar_start():
    idx = pd.DatetimeIndex([pd.Timestamp("2026-12-01 14:30", tz="UTC"), pd.Timestamp("2026-12-01 14:31", tz="UTC")])
    df = pd.DataFrame({"Open": [100.1, 100.2], "High": [100.5, 100.6], "Low": [99.9, 100.0],
                       "Close": [100.2, 100.3], "Volume": [10, 20]}, index=idx)
    p = YFinanceProvider(yf_module=FakeYF(df), sleep=lambda s: None)
    p.limiter.min_interval = 0
    bars = p.intraday("US", "AAPL", "2026-12-01", "1m")
    assert bars[0].start == datetime(2026, 12, 1, 9, 30, tzinfo=cal.NEW_YORK)
    assert bars[0].open == D("100.1000") and isinstance(bars[0].open, D)


def test_alpaca_primary_env_prefers_iex_premarket(monkeypatch):
    monkeypatch.setenv("DAYTRADE_ALPACA_API_KEY", "fake-primary-id")
    monkeypatch.setenv("DAYTRADE_ALPACA_API_SECRET", "fake-primary-secret")
    monkeypatch.setenv("DAYTRADE_ALPACA_API_KEY_ID", "fake-legacy-id")
    monkeypatch.setenv("DAYTRADE_ALPACA_API_SECRET_KEY", "fake-legacy-secret")
    d = "2026-12-01"
    bar = {"o": 100, "h": 101, "l": 99, "c": 100, "v": 20}
    http = FakeHttp({"/stocks/AAPL/bars": {"*": {"bars": [
        {**bar, "t": f"{d}T14:00:00Z"}, {**bar, "t": f"{d}T14:30:00Z"},
    ]}}})
    received = []
    original = http.get_json

    def get_json(url, params, headers):
        received.append(headers)
        return original(url, params, headers)

    monkeypatch.setattr(http, "get_json", get_json)
    # real clock far after the trade date: SIP covers the whole window, IEX is not needed
    alpaca = AlpacaDataProvider(http=http, clock=lambda: datetime(2026, 12, 2, 12, tzinfo=cal.NEW_YORK))
    class NoYF:  # yfinance only fills price; returns nothing here
        def intraday(self, *a, **k):
            return []

    svc = LiveMarketData(alpaca=alpaca, yfp=NoYF())
    bars = svc._premarket("AAPL", d, cal.local_dt("US", d, "09:20"))
    assert [b.volume for b in bars] == [20]
    assert http.calls[0][1]["feed"] == "sip" and len(http.calls) == 1
    assert received == [{"APCA-API-KEY-ID": "fake-primary-id", "APCA-API-SECRET-KEY": "fake-primary-secret"}]
    monkeypatch.delenv("DAYTRADE_ALPACA_API_KEY")
    monkeypatch.delenv("DAYTRADE_ALPACA_API_SECRET")
    assert AlpacaDataProvider().is_enabled()
