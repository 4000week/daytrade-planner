import json
from datetime import datetime

import pandas as pd
import pytest
import requests
import yfinance

from daytrade import calendar as cal, cli


@pytest.mark.parametrize("simulate_failure", [False, True], ids=["success", "failure"])
def test_providers_check_reports_readonly_samples_and_hides_credentials(monkeypatch, capsys, simulate_failure):
    keys = ("fake-fugle-key", "fake-finnhub-key", "fake-alpaca-id", "fake-alpaca-secret")
    for var, key in zip(("FUGLE_API_KEY", "FINNHUB_API_KEY", "ALPACA_API_KEY", "ALPACA_API_SECRET"), keys):
        monkeypatch.setenv(f"DAYTRADE_{var}", key)
    now = datetime(2026, 12, 2, 8, tzinfo=cal.TAIPEI)
    monkeypatch.setattr(cli, "_now", lambda: now)
    day = "2026-12-01"
    tw_sample = {"open": 100, "high": 101, "low": 99, "close": 100, "volume": 200}
    candle = {**tw_sample, "date": f"{day}T09:00:00+08:00"}
    alpaca_bar = {"t": f"{day}T14:30:00Z", "o": 100, "h": 101, "l": 99, "c": 100, "v": 20}
    calls = []
    feeds = []
    from daytrade.providers import alpaca as alpaca_mod
    monkeypatch.setattr(alpaca_mod, "_utc_now", lambda: now.astimezone(cal.NEW_YORK))

    def fake_get(self, url, *, params, headers, timeout):
        calls.append(url.split("/")[-1])
        status = 200
        if url.endswith("/MI_INDEX"):
            assert params["date"] == "20261201"
            body = {"stat": "OK", "tables": [{
                "fields": ["證券代號", "證券名稱", "成交股數", "成交金額", "開盤價", "最高價", "最低價", "收盤價"],
                "data": [["2330", "台積電", "200", "20000", "100", "101", "99", "100"]],
            }]}
        elif "/stock/intraday/candles/2330" in url:
            assert params == {"timeframe": "1"} and headers["X-API-KEY"] == keys[0]
            body = {"data": [candle]}
        elif "/stock/historical/candles/2330" in url:
            assert params == {"from": day, "to": day, "timeframe": "1"} and headers["X-API-KEY"] == keys[0]
            body = {"data": [{**candle, "date": f"{day}T01:01:00Z"}, candle]}
        elif url.endswith("/quote"):
            assert params == {"symbol": "AAPL"} and headers["X-Finnhub-Token"] == keys[1]
            body = {"c": 100, "t": int(now.timestamp()), "ignored": keys[1]}
        elif url.endswith("/stock/profile2"):
            assert params == {"symbol": "AAPL"} and headers["X-Finnhub-Token"] == keys[1]
            body = {"name": keys[1]}
        elif url.endswith("/stocks/AAPL/bars"):
            assert headers["APCA-API-KEY-ID"] == keys[2] and headers["APCA-API-SECRET-KEY"] == keys[3]
            feeds.append(params["feed"])
            assert params["feed"] == "sip" or params["feed"] == "iex"
            if params["feed"] == "sip":  # SIP end clamped to (fake) now - 16 min
                assert params["end"] == "2026-12-01T18:44:00-05:00"
            assert "page_token" not in params
            if params["timeframe"] == "1Day":
                assert params["start"] == f"{day}T00:00:00-05:00"
                assert params["end"] == f"{day}T23:59:59-05:00"
            if params["timeframe"] == "1Day" and simulate_failure:
                status = 429
                body = {"error": keys[3]}
            else:
                bar = {**alpaca_bar, "t": f"{day}T05:00:00Z"} if params["timeframe"] == "1Day" else alpaca_bar
                body = {"bars": [bar], "next_page_token": "unused-page"}
        else:
            raise AssertionError("收到非預期的請求")
        response = requests.Response()
        response.status_code = status
        response._content = json.dumps(body).encode()
        return response

    class FakeTicker:
        def __init__(self, symbol):
            self.symbol = symbol

        def history(self, *, start, interval, raise_errors, **kwargs):
            assert (start, interval, raise_errors) == (day, "1m", True)
            assert self.symbol in {"2330.TW", "AAPL"}
            if self.symbol == "AAPL" and simulate_failure:
                raise requests.ConnectionError(f"https://example.invalid/?token={keys[3]}")
            ts = "01:00" if self.symbol == "2330.TW" else "14:30"
            return pd.DataFrame({"Open": [100], "High": [101], "Low": [99], "Close": [100], "Volume": [10]},
                                index=pd.DatetimeIndex([f"{day}T{ts}:00Z"]))

    monkeypatch.setattr(requests.Session, "get", fake_get)
    monkeypatch.setattr(yfinance, "Ticker", FakeTicker)
    assert cli.main(["providers-check"]) == int(simulate_failure)
    captured = capsys.readouterr()
    assert not captured.err
    for value in (*keys, "https://", "X-API-KEY", "X-Finnhub-Token", "APCA-API-"):
        assert value not in captured.out
    lines = captured.out.splitlines()
    assert len(lines) == 10
    assert len(calls) == 8
    assert feeds == ["sip", "iex", "iex"]
    assert any("Alpaca" in line and "SIP" in line and "延遲 15 分鐘" in line and "1 筆" in line for line in lines)
    assert any("Alpaca" in line and "IEX" in line and "即時" in line and "1 筆" in line for line in lines)
    assert any("Fugle" in line and "historical" in line and "2 筆" in line
               and "09:00:00+08:00" in line and "09:01:00+08:00" in line for line in lines)
    assert any("Finnhub" in line and "quote" in line and "1 筆" in line for line in lines)
    assert any("Finnhub" in line and "profile2" in line and "1 筆" in line for line in lines)
    assert any("Alpaca" in line and "1Day" in line and ("HTTP 429" if simulate_failure else "HTTP 200／成功") in line
               for line in lines)
    assert any("yfinance" in line and "AAPL" in line and ("失敗" if simulate_failure else "成功") in line
               for line in lines)
