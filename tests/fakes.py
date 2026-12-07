from datetime import date, datetime, timedelta
from decimal import Decimal as D

from conftest import session_bars, tw_history

from daytrade import calendar as cal
from daytrade.db import store
from daytrade.jobs import JobContext
from daytrade.notify.console import ConsoleNotifier
from daytrade.tw.screener import TwScreenInput
from daytrade.types import Bar, DailyBar
from daytrade.us.screener import UsSymbolInput


class FakeData:
    def __init__(self):
        self.tw = {}           # date -> TwScreenInput
        self.us = {}           # date -> list[UsSymbolInput]
        self.bars = {}         # (market, sym, date, interval) -> list[Bar]
        self.official = {}     # (market, sym, date) -> DailyBar
        self.cutoffs = []
        self.volume_refs = {}  # (sym, date) -> TwVolumeReference (default: unavailable)
        self.providers = {}    # (market, sym, date, interval) -> provider name (default "fake")

    def tw_volume_reference(self, s, d):
        return self.volume_refs.get((s, d))

    def tw_screen_input(self, d, cutoff, params, deadline=None):
        self.deadlines = getattr(self, 'deadlines', []) + [deadline]
        self.cutoffs.append(("TW", d, cutoff))
        return self.tw[d]

    def us_screen_symbols(self, d, cutoff, params):
        self.cutoffs.append(("US", d, cutoff))
        return [s for s in self.us.get(d, [])], []

    def intraday(self, m, s, d, iv):
        return self.providers.get((m, s, d, iv), "fake"), self.bars.get((m, s, d, iv), [])

    def official_daily(self, m, s, d):
        return "fake", self.official.get((m, s, d))

    def engine_ref(self, m, s, d, cutoff):
        return {"prev_close": D("100"), "ref_price": D("100"), "name": s}


def tw_input(d, symbols, close="100"):
    hist = {s: tw_history(close=close, trade_date=d) for s in symbols}
    return TwScreenInput(trade_date=d, history=hist, names={s: f"測試{s}" for s in symbols},
                         daytrade_set=set(symbols), groups={s: s for s in symbols},
                         t86={"x": {}}, t86_dates=["x"])


def set_tw_day(fd, d, symbols, fills=None, close="100"):
    """fills: symbol -> 'tp' | 'close' | 'none' | 'halt'."""
    fd.tw[d] = tw_input(d, symbols)
    for s in symbols:
        mode = (fills or {}).get(s, "tp")
        ov = {}
        c = D("100.2")
        if mode in ("tp", "close"):
            ov[10] = ("100", "100", "99", "99.6")
        if mode == "tp":
            ov[20] = ("100.4", "102", "100.4", "100.8")
        if mode == "close":
            c = D(close)
        fd.bars[("TW", s, d, "1m")] = session_bars("TW", d, "100", ov)
        official_high = D("102") if mode == "tp" else D("101")
        fd.official[("TW", s, d)] = DailyBar(d, D("100"), official_high, D("99"), c, 1, D(1))


def us_symbol(sym, d, sector="Technology", pm_change="0.02", catalyst="yes", mcap="2000000000000"):
    daily = []
    cur = date.fromisoformat(d)
    for i in range(25):
        cur = cal.prev_trading_day("US", cur)
        daily.append(DailyBar(cur.isoformat(), D("100"), D("101.5"), D("98.5"), D("100"), 5_000_000, D("500000000")))
    pm = []
    t = cal.local_dt("US", d, "04:00")
    price = D("100") * (1 + D(pm_change))
    while t < cal.local_dt("US", d, "09:20"):
        pm.append(Bar(t, price, price, price, price, 5000))
        t += timedelta(minutes=1)
    return UsSymbolInput(symbol=sym, name=sym, quote_type="EQUITY", market_cap=D(mcap), sector=sector, daily=daily,
                         premarket=pm, catalyst=catalyst, catalyst_strong=True, catalyst_detail="財報公布")


def make_ctx(tmp_path, start="2026-12-01", data=None, dry_run=False):
    conn = store.connect(tmp_path / "t.sqlite3")
    store.init_db(conn, start_trade_date=start, now=datetime(2026, 12, 1, 7, tzinfo=cal.TAIPEI))
    clock = {"t": datetime(2026, 12, 1, 7, tzinfo=cal.TAIPEI)}
    ctx = JobContext(conn=conn, data=data or FakeData(), notifier=ConsoleNotifier(stream=open("/dev/null", "w")),
                     now=lambda: clock["t"], dry_run=dry_run, out=lambda s: None,
                     db_path=str(tmp_path / "t.sqlite3"), backup=False)
    return ctx, clock


TIMES = {"TW": {"prepare": "07:30", "lock": "08:30", "notify_pre": "08:35", "reconcile": "14:30", "notify_post": "14:35"},
         "US": {"prepare": "08:45", "lock": "09:20", "notify_pre": "09:21", "reconcile": "16:20", "notify_post": "16:25"}}


def run_day(ctx, clock, market, d, jobs=("prepare", "lock", "notify_pre", "reconcile", "notify_post")):
    from daytrade.jobs import run_job
    out = {}
    for j in jobs:
        clock["t"] = cal.local_dt(market, d, TIMES[market][j])
        out[j] = run_job(ctx, market, d, j)
    return out
