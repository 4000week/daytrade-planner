"""Read-only provider smoke checks with allowlisted diagnostic output."""
from __future__ import annotations

import logging
from datetime import datetime
from warnings import catch_warnings, filterwarnings

from daytrade import calendar as cal
from daytrade.providers.alpaca import AlpacaDataProvider, SipUnavailable
from daytrade.providers.base import HttpClient, ProviderDisabled
from daytrade.providers.finnhub import FinnhubProvider
from daytrade.providers.fugle import FugleProvider
from daytrade.providers.twse import TwseProvider
from daytrade.providers.yf import YFinanceProvider


def _last_session(market: str, now: datetime) -> str:
    day = cal.market_today(market, now)
    if cal.is_trading_day(market, day) and now >= cal.session_bounds(market, day)[1]:
        return day.isoformat()
    return cal.prev_trading_day(market, day).isoformat()


def _bar_sample(bars):
    return len(bars), [bar.start for bar in bars]


def _quote_sample(quote: dict) -> tuple[int, list[datetime]]:
    if not quote.get("t"):
        return 0, []
    return 1, [datetime.fromtimestamp(quote["t"], tz=cal.NEW_YORK)]


def check_providers(now: datetime, out=print) -> int:
    def client():
        return HttpClient(timeout=10, max_attempts=1)

    tw_day, us_day = (_last_session(m, now) for m in ("TW", "US"))
    twse = TwseProvider(http=client())
    yf = YFinanceProvider(max_attempts=1, raise_history_errors=True)
    fugle = FugleProvider(http=client())
    finnhub = FinnhubProvider(http=client())
    alpaca = AlpacaDataProvider(http=client(), first_page_only=True)

    def twse_sample():
        rows = twse.daily_quotes(tw_day) or {}
        return len(rows), [entry[0].date for entry in rows.values()]

    def profile_sample():
        return int(bool(finnhub.profile2("AAPL"))), []

    def alpaca_daily_sample():
        bar = alpaca.daily("AAPL", us_day)
        return (1, [bar.date]) if bar else (0, [])

    def yf_sample(market, symbol, day):
        logger = logging.getLogger("yfinance")
        was_disabled = logger.disabled
        logger.disabled = True
        try:
            with catch_warnings():
                filterwarnings("ignore", message="'raise_errors' deprecated", category=DeprecationWarning)
                return _bar_sample(yf.intraday(market, symbol, day))
        finally:
            logger.disabled = was_disabled

    twse_note = "公開盤後行情，休市或尚未公布時可能無資料"
    yf_note = "免費 1 分 K 僅提供近期資料，休市時段無成交"
    fugle_note = "免費方案有流量限制，當日分 K 於開市後陸續提供"
    finnhub_note = "免費方案有流量與資料存取限制，休市時報價可能沿用上一筆"
    alpaca_note = "免費方案使用 IEX，成交量會低估，盤前資料可能稀少，此處僅取首批資料"
    sip_note = "全市場（SIP）資料，免費方案僅能查詢 15 分鐘以前的資料（結束時間自動提前 16 分鐘），此處僅取首批資料"
    iex_note = "IEX 即時資料，僅占全市場成交量一小部分，盤前量為下限，此處僅取首批資料"
    probes = (
        ("TWSE", "MI_INDEX", twse, twse_sample, twse_note),
        ("yfinance", "2330.TW 1 分 K", yf, lambda: yf_sample("TW", "2330", tw_day), yf_note),
        ("yfinance", "AAPL 1 分 K", yf, lambda: yf_sample("US", "AAPL", us_day), yf_note),
        ("Fugle", "2330 intraday 1 分 K", fugle, lambda: _bar_sample(fugle.intraday_candles("2330")), fugle_note),
        ("Fugle", "2330 historical 1 分 K", fugle,
         lambda: _bar_sample(fugle.historical_candles("2330", tw_day)), fugle_note),
        ("Finnhub", "AAPL quote", finnhub, lambda: _quote_sample(finnhub.quote("AAPL")), finnhub_note),
        ("Finnhub", "AAPL profile2", finnhub, profile_sample, finnhub_note),
        ("Alpaca", "AAPL 1Min SIP（延遲 15 分鐘）", alpaca,
         lambda: _bar_sample(alpaca.intraday("AAPL", us_day, feed="sip")), sip_note),
        ("Alpaca", "AAPL 1Min IEX（即時）", alpaca,
         lambda: _bar_sample(alpaca.intraday("AAPL", us_day, feed="iex")), iex_note),
        ("Alpaca", "AAPL 1Day", alpaca, alpaca_daily_sample, alpaca_note),
    )
    failed = False
    for name, endpoint, provider, sample, note in probes:
        http = getattr(provider, "http", None)
        if http is not None:
            http.last_status = None
        count, times = 0, []
        # yfinance may log raw upstream errors on its own.
        try:
            count, times = sample()
            state = "成功" if count else "無資料"
        except ProviderDisabled:
            state = "略過（尚未設定金鑰）"
        except SipUnavailable:
            state = "無法使用（方案不允許查詢近期 SIP 資料，盤前量改用 IEX）"
        except Exception:
            state = "失敗"
            failed = True
        status = getattr(http, "last_status", None)
        if type(status) is int and 100 <= status <= 599:
            state = f"HTTP {status}／{state}"
        bounds = f"{min(times)} ～ {max(times)}" if times else "—"
        out(f"{name}｜{endpoint}｜{state}｜{count} 筆｜樣本時間（最早至最晚）{bounds}｜{note}")
    return int(failed)
