"""Market data service used by jobs: combines providers with fallbacks, look-ahead
cutoffs and raw-response snapshots. Missing API keys -> adapter disabled -> fallback."""
from __future__ import annotations

import json
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Callable

from daytrade import calendar as cal
from daytrade import config as cfg
from daytrade.db import store
from daytrade.money import D
from daytrade.providers.alpaca import AlpacaDataProvider, SipUnavailable
from daytrade.providers.base import Deadline, ProviderError, bars_before, daily_before
from daytrade.providers.finnhub import FinnhubProvider
from daytrade.providers.fugle import FugleProvider
from daytrade.providers.twse import TwseProvider
from daytrade.providers.yf import YFinanceProvider
from daytrade.tw.screener import TwScreenInput
from daytrade.types import Alert, Bar, DailyBar, TwVolumeReference
from daytrade.us.screener import UsSymbolInput

# Application-level retry for required TW premarket datasets (in addition to HttpClient).
TW_PREMARKET_PROVIDER = "tw_premarket"
TW_PREMARKET_RETRY_ATTEMPTS = 3
TW_PREMARKET_RETRY_BACKOFFS = (5.0, 15.0)  # seconds after failed attempt 1 and 2
DATA_STALE_SNAPSHOT = "DATA_STALE_SNAPSHOT"
TW_PREMARKET_DATASET_ZH = {
    "history": "日線資料",
    "daytrade": "當沖標的名單",
    "punish": "處置股公告",
    "notice": "注意股公告",
    "exright": "除權息資料",
}
# Snapshot reuse rules (spec 5.1.1): history needs the previous close; the daytrade list may be
# reused only when the snapshot belongs to the immediately previous trading day; punish (disposal
# stocks), notice and exright are never reused (an announcement made last night would be missing
# from yesterday's list, so a stale list could let a restricted stock through): when they cannot be
# fetched the day goes flat and a critical alert fires.
TW_SNAPSHOT_LIST_DATASETS = ("daytrade",)
TW_NO_SNAPSHOT_DATASETS = ("punish", "notice", "exright")
# Per-dataset share of the overall fetch budget (fix: one slow dataset must not starve the rest).
# Each dataset may use at most remaining * weight / (sum of the weights of the datasets still to
# fetch, itself included); time it does not use rolls forward to the later ones.
TW_DATASET_ORDER = ("history", "daytrade", "punish", "notice", "exright")
TW_DATASET_BUDGET_WEIGHTS = {"history": 4.0, "daytrade": 2.0, "punish": 2.0, "notice": 2.0, "exright": 2.0}


def format_snapshot_time(fetched_at: str) -> str:
    """Turn a timezone-aware ISO timestamp into 'YYYY-MM-DD HH:MM 台北'."""
    dt = datetime.fromisoformat(fetched_at)
    if dt.tzinfo is None:
        raise ValueError("naive datetime not allowed")
    local = dt.astimezone(cal.TAIPEI)
    return f"{local.strftime('%Y-%m-%d %H:%M')} 台北"


@dataclass(frozen=True)
class PremarketData:
    bars: list[Bar]
    volume_source: str                     # sip | sip+iex | iex | none
    volume_covered_until: datetime | None  # end of full-market (SIP) coverage, or IEX end if IEX only


class RawCache:
    """raw_source_snapshot-backed cache for non-bar responses."""

    def __init__(self, conn, now_fn):
        self.conn = conn
        self.now_fn = now_fn

    def get(self, provider: str, dataset: str, as_of: str):
        r = self.conn.execute("SELECT payload FROM raw_source_snapshot WHERE provider=? AND dataset=? AND as_of=?"
                              " ORDER BY fetched_at DESC LIMIT 1", (provider, dataset, as_of)).fetchone()
        return None if r is None else json.loads(r[0])

    def put(self, provider: str, dataset: str, as_of: str, payload) -> None:
        h = store.content_hash(payload)
        now_s = store.iso(self.now_fn())
        self.conn.execute(
            "INSERT INTO raw_source_snapshot (snapshot_id, provider, dataset, as_of, content_hash, payload, fetched_at,"
            " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(snapshot_id) DO NOTHING",
            (f"{provider}:{dataset}:{as_of}:{h[:16]}", provider, dataset, as_of, h,
             json.dumps(payload, ensure_ascii=False), now_s, now_s, now_s))

    def get_latest(self, provider: str, dataset: str, accept: Callable[[dict], bool] | None = None) -> dict | None:
        """Newest snapshot = highest as_of, then latest fetched_at (a late re-fetch of an OLDER date
        must never outrank a newer date). With `accept`, the newest snapshot that passes it: a row
        that is newer but not usable (e.g. today's own) must not hide an older usable one."""
        rows = self.conn.execute(
            "SELECT payload, fetched_at, as_of FROM raw_source_snapshot WHERE provider=? AND dataset=?"
            " ORDER BY as_of DESC, fetched_at DESC LIMIT 60", (provider, dataset)).fetchall()
        for r in rows:
            snap = {"payload": json.loads(r[0]), "fetched_at": r[1], "as_of": r[2]}
            if accept is None or accept(snap):
                return snap
        return None


class LiveMarketData:
    def __init__(self, conn=None, twse: TwseProvider | None = None, yfp: YFinanceProvider | None = None,
                 fugle: FugleProvider | None = None, finnhub: FinnhubProvider | None = None,
                 alpaca: AlpacaDataProvider | None = None, now_fn=None, today: str | None = None,
                 sleep: Callable[[float], None] = time.sleep):
        self.now_fn = now_fn or (lambda: datetime.now(cal.TAIPEI))
        self.sleep = sleep
        self.deadline: Deadline | None = None    # deadline in force right now (overall or one dataset's)
        self._overall: Deadline | None = None    # overall budget of the running tw_screen_input
        raw = RawCache(conn, self.now_fn) if conn is not None else None
        self.cache = raw
        self.twse = twse or TwseProvider(raw=raw, today=today)
        self.yf = yfp or YFinanceProvider()
        self.fugle = fugle or FugleProvider()
        self.finnhub = finnhub or FinnhubProvider()
        self.alpaca = alpaca or AlpacaDataProvider()
        self._pm: dict[tuple, PremarketData] = {}
        self._daily: dict[tuple, list[DailyBar]] = {}
        self.log: list[str] = []

    def provider_status(self) -> dict:
        return {"twse": "已啟用", "yfinance": "已啟用", "fugle": self.fugle.status(),
                "finnhub": self.finnhub.status(), "alpaca": self.alpaca.status()}

    # ------------------------------------------------------------ TW
    def _snapshot_usable(self, dataset: str, trade_date: str, snap: dict) -> bool:
        """The only gate for reusing a snapshot (see TW_SNAPSHOT_LIST_DATASETS)."""
        if dataset in TW_NO_SNAPSHOT_DATASETS:
            return False
        prev = cal.prev_trading_day("TW", trade_date).isoformat()
        if dataset == "history":
            if snap["as_of"] == trade_date:
                return True
            used = (snap.get("payload") or {}).get("used") or []
            return bool(used) and used[0] == prev
        if dataset in TW_SNAPSHOT_LIST_DATASETS:
            return snap["as_of"] == prev
        return False

    def _sub_deadline(self, dataset: str) -> Deadline | None:
        """Sub-budget of one dataset inside the overall budget (None = unbounded run)."""
        overall = self._overall
        if overall is None:
            return None
        rest = TW_DATASET_ORDER[TW_DATASET_ORDER.index(dataset):]
        share = TW_DATASET_BUDGET_WEIGHTS[dataset] / sum(TW_DATASET_BUDGET_WEIGHTS[d] for d in rest)
        sub = Deadline(max(0.0, overall.remaining()) * share, clock=overall.clock)
        sub.reason = overall.reason
        return sub

    def _set_deadline(self, dl: Deadline | None) -> None:
        self.deadline = dl
        http = getattr(self.twse, "http", None)
        if http is not None:
            http.deadline = dl

    def _fail_note(self, dataset: str, sub: Deadline | None) -> str:
        label = TW_PREMARKET_DATASET_ZH[dataset]
        overall = self._overall
        if overall is not None and overall.expired():
            return f"{label}：{overall.reason or '抓取時間預算已用完'}，沒有再嘗試抓取"
        if sub is not None and sub.expired():
            return f"{label}：該項資料的時間額度（{sub.seconds:.0f} 秒）用完"
        return f"{label}：重試 {TW_PREMARKET_RETRY_ATTEMPTS} 次仍取不到"

    def _required_tw(self, dataset: str, trade_date: str, fetch, pack, unpack, stale: list, notes: list | None = None):
        """Retry a required TW premarket dataset within its sub-budget, then fall back to the
        last-good snapshot when the dataset allows it."""
        notes = [] if notes is None else notes
        dl = self._sub_deadline(dataset)
        self._set_deadline(dl)
        try:
            return self._required_tw_inner(dataset, trade_date, fetch, pack, unpack, stale, notes, dl)
        finally:
            self._set_deadline(self._overall)

    def _required_tw_inner(self, dataset, trade_date, fetch, pack, unpack, stale, notes, dl):
        for attempt in range(1, TW_PREMARKET_RETRY_ATTEMPTS + 1):
            if dl is not None and dl.expired():
                break
            try:
                result = fetch()
            except ProviderError as exc:
                self.log.append(f"{dataset}: {exc}")
                result = None
            if result is not None:
                if self.cache is not None and dataset not in TW_NO_SNAPSHOT_DATASETS:
                    self.cache.put(TW_PREMARKET_PROVIDER, dataset, trade_date, pack(result))
                return result
            if attempt < TW_PREMARKET_RETRY_ATTEMPTS:
                pause = TW_PREMARKET_RETRY_BACKOFFS[attempt - 1]
                if dl is not None and dl.remaining() <= pause:
                    break   # no sleep that would end after the deadline: use the fallback now
                self.sleep(pause)
        if dataset in TW_NO_SNAPSHOT_DATASETS:
            notes.append(self._fail_note(dataset, dl))
            return None
        snap = None if self.cache is None else self.cache.get_latest(
            TW_PREMARKET_PROVIDER, dataset, accept=lambda sn: self._snapshot_usable(dataset, trade_date, sn))
        if snap is None:
            notes.append(self._fail_note(dataset, dl) + "，也沒有可用的前一交易日快照")
            return None
        try:
            value = unpack(snap["payload"])
        except (TypeError, KeyError, ValueError, IndexError) as exc:
            self.log.append(f"{dataset} snapshot: {exc}")
            notes.append(self._fail_note(dataset, dl) + "，快照內容無法讀取")
            return None
        stale.append({"dataset": dataset, "label": TW_PREMARKET_DATASET_ZH[dataset],
                      "fetched_at": snap["fetched_at"], "as_of": snap["as_of"]})
        return value

    def tw_screen_input(self, trade_date: str, cutoff: datetime, params: dict,
                        deadline: Deadline | None = None) -> TwScreenInput:
        """deadline: overall budget for every TWSE request, retry and sleep in this call
        (None = unbounded, only for tools and tests)."""
        self._overall = deadline
        self._set_deadline(deadline)
        try:
            return self._tw_screen_input(trade_date, cutoff, params)
        finally:
            self._overall = None
            self._set_deadline(None)

    def _tw_screen_input(self, trade_date: str, cutoff: datetime, params: dict) -> TwScreenInput:
        def safe(fn, label):
            try:
                return fn()
            except ProviderError as exc:
                self.log.append(f"{label}: {exc}")
                return None

        def pack_history(result):
            hist, names, used = result
            return {"history": {s: [b.to_json() for b in bars] for s, bars in hist.items()},
                    "names": names, "used": used}

        def unpack_history(payload):
            hist = {s: [DailyBar.from_json(b) for b in bars] for s, bars in payload["history"].items()}
            hist = {s: daily_before(bars, trade_date) for s, bars in hist.items()}
            return hist, payload["names"], list(payload["used"])

        def pack_daytrade(result):
            ok, susp = result
            return {"ok": sorted(ok), "suspended": sorted(susp)}

        def unpack_daytrade(payload):
            return set(payload["ok"]), set(payload["suspended"])

        def pack_symbol_set(result):
            return sorted(result)

        def unpack_symbol_set(payload):
            return set(payload)

        def fetch_history():
            hist, names, used = self.twse.history(trade_date, 21)
            return {s: daily_before(b, trade_date) for s, b in hist.items()}, names, used

        stale: list[dict] = []
        notes: list[str] = []
        hist_names = self._required_tw("history", trade_date, fetch_history, pack_history, unpack_history, stale,
                                       notes)
        if hist_names is None:
            return TwScreenInput(trade_date, {}, {}, None, missing_notes=notes)
        hist, names, used = hist_names
        dt = self._required_tw("daytrade", trade_date, lambda: self.twse.daytrade_list(trade_date),
                               pack_daytrade, unpack_daytrade, stale, notes)
        punish = self._required_tw("punish", trade_date, lambda: self.twse.punish_set(trade_date),
                                   pack_symbol_set, unpack_symbol_set, stale, notes)
        notice = self._required_tw("notice", trade_date, lambda: self.twse.notice_set(trade_date),
                                   pack_symbol_set, unpack_symbol_set, stale, notes)
        exright = self._required_tw("exright", trade_date, lambda: self.twse.exright_set(trade_date),
                                    pack_symbol_set, unpack_symbol_set, stale, notes)
        t86_dates = used[:3]
        t86 = {}
        for d in t86_dates:
            r = safe(lambda d=d: self.twse.t86(d), f"T86 {d}")
            if r is not None:
                t86[d] = r
        source_alerts: list[Alert] = []
        if stale and None not in (dt, punish, notice, exright):   # a day that goes empty uses no snapshot
            parts = [f"{item['label']}（快照時間：{format_snapshot_time(item['fetched_at'])}）" for item in stale]
            source_alerts.append(Alert(
                "critical", DATA_STALE_SNAPSHOT,
                "台股盤前必要資料改用先前成功取得的快照，資料可能過期：" + "、".join(parts)
                + "。處置股、注意股與除權息資料不沿用快照，本次已取得最新資料。請人工確認。",
                {"stale": stale}))
        return TwScreenInput(
            trade_date=trade_date, history=hist, names=names,
            daytrade_set=None if dt is None else dt[0], daytrade_suspended=set() if dt is None else dt[1],
            punish_set=punish, notice_set=notice, exright_set=exright,
            groups=safe(self.twse.industry, "industry"),
            t86=t86 if len(t86) == len(t86_dates) else None, t86_dates=t86_dates,
            source_alerts=source_alerts, missing_notes=notes)

    # ------------------------------------------------------------ US
    def _us_daily(self, symbol: str, trade_date: str) -> list[DailyBar]:
        key = (symbol, trade_date)
        if key not in self._daily:
            start = (date.fromisoformat(trade_date) - timedelta(days=50)).isoformat()
            self._daily[key] = daily_before(self.yf.daily("US", symbol, start, trade_date), trade_date)
        return self._daily[key]

    def _premarket(self, symbol: str, trade_date: str, cutoff: datetime) -> list[Bar]:
        return self._premarket_data(symbol, trade_date, cutoff).bars

    def _premarket_data(self, symbol: str, trade_date: str, cutoff: datetime) -> PremarketData:
        """Pre-market 1-minute bars merged by minute with priority SIP > IEX > yfinance.

        - Alpaca SIP (full market, free plan delayed 15 min): end = min(cutoff, now_utc - 16 min).
        - Alpaca IEX (real time, sparse): only fills minutes at/after the SIP coverage end, so the
          same minute is never counted twice. SIP + IEX is a LOWER bound of full-market volume.
        - yfinance prepost 1m: price only; its volume is forced to 0 (always 0 upstream anyway).
        volume_source: sip | sip+iex | iex | none (none = neither SIP nor IEX responded = unknown)."""
        key = (symbol, trade_date, cutoff)
        if key not in self._pm:
            sip_ok = iex_ok = False
            sip_end = None
            sip_bars: list[Bar] = []
            iex_bars: list[Bar] = []
            iex_end = None
            if self.alpaca.is_enabled():
                try:
                    sip_bars, sip_end = self.alpaca.intraday_window(symbol, trade_date, "1Min", feed="sip", end=cutoff)
                    sip_ok = True
                except SipUnavailable as exc:
                    self.log.append(f"alpaca sip {symbol}: {exc}（改用 IEX）")
                except ProviderError as exc:
                    self.log.append(f"alpaca sip {symbol}: {exc}")
                if not sip_ok or sip_end < cutoff:
                    try:
                        iex_bars, iex_end = self.alpaca.intraday_window(symbol, trade_date, "1Min", feed="iex",
                                                                        end=cutoff)
                        iex_ok = True
                    except ProviderError as exc:
                        self.log.append(f"alpaca iex {symbol}: {exc}")
            merged: dict[datetime, Bar] = {}
            for b in sip_bars:
                merged[b.start] = b
            for b in iex_bars:
                if b.start not in merged and (not sip_ok or b.start >= sip_end):
                    merged[b.start] = b
            ordered = sorted(bars_before(merged.values(), cutoff), key=lambda b: b.start)
            if not ordered or ordered[-1].start < cutoff - timedelta(minutes=1):
                try:  # price only; volume from yfinance extended hours is not trusted
                    for b in self.yf.intraday("US", symbol, trade_date, "1m", prepost=True):
                        if b.start not in merged:
                            merged[b.start] = Bar(b.start, b.open, b.high, b.low, b.close, 0)
                except ProviderError as exc:
                    self.log.append(f"premarket {symbol}: {exc}")
            if sip_ok and iex_ok:
                source, covered = "sip+iex", sip_end
            elif sip_ok:
                source, covered = "sip", sip_end
            elif iex_ok:
                source, covered = "iex", iex_end
            else:
                source, covered = "none", None
            bars = sorted(bars_before(merged.values(), cutoff), key=lambda b: b.start)  # look-ahead guard
            self._pm[key] = PremarketData(bars, source, covered)
        return self._pm[key]

    def _catalyst(self, symbol: str, trade_date: str, cutoff: datetime, params: dict) -> tuple[str, bool, str]:
        kws = [k.lower() for k in params["us"]["catalyst_keywords"]]
        prev = cal.prev_trading_day("US", trade_date)
        win_start = cal.local_dt("US", prev, "16:00")
        news, covered, earnings_known, strong, detail = [], False, False, False, ""
        if self.finnhub.is_enabled():
            try:
                news = self.finnhub.company_news(symbol, prev.isoformat(), trade_date)
                covered = True
                for e in self.finnhub.earnings(symbol, prev.isoformat(), trade_date):
                    hour = (e.get("hour") or "").lower()
                    if (e.get("date") == prev.isoformat() and hour in ("amc", "")) or \
                            (e.get("date") == trade_date and hour in ("bmo", "")):
                        strong, detail = True, "財報公布"
                earnings_known = True
            except ProviderError as exc:
                self.log.append(f"finnhub {symbol}: {exc}")
        if not earnings_known:
            try:
                eds = self.yf.earnings_dates(symbol)
                if eds:
                    earnings_known = True
                    for ed in eds:
                        if win_start <= ed.astimezone(cal.NEW_YORK) < cutoff:
                            strong, detail = True, "財報公布"
            except ProviderError:
                pass
        if not covered:
            try:
                yn = self.yf.news(symbol)
                times = [n["published"] for n in yn if n["published"] is not None]
                if times and min(times) <= win_start:
                    covered = True
                news = yn
            except ProviderError:
                pass
        for n in news:
            when = n.get("published")
            if when is None or not (win_start <= when < cutoff):
                continue
            title = (n.get("title") or "").lower()
            if any(k in title for k in kws):
                hit = next(k for k in kws if k in title)
                if "upgrade" in hit or "beat" in hit or "guidance" in hit or "target" in hit:
                    strong = True
                detail = detail or f"新聞關鍵字「{hit}」"
                return "yes", strong, detail
        if strong:
            return "yes", True, detail
        if earnings_known and covered:
            return "no", False, ""
        return "unavailable", False, ""

    def us_screen_symbols(self, trade_date: str, cutoff: datetime, params: dict) -> tuple[list[UsSymbolInput], list[Alert]]:
        us = params["us"]
        out, al = [], []
        for sym in us["seed_universe"]:
            s = UsSymbolInput(symbol=sym, alpaca_configured=self.alpaca.is_enabled())
            try:
                s.daily = self._us_daily(sym, trade_date)
            except ProviderError as exc:
                self.log.append(f"daily {sym}: {exc}")
                out.append(s)
                continue
            # cheap daily pre-filter before costly calls (price, liquidity)
            if len(s.daily) >= 20:
                prev = s.daily[0].close
                adv = sum(Decimal(b.volume or 0) for b in s.daily[:20]) / 20
                if not (D(us["price_min"]) <= prev <= D(us["price_max"])) or adv < D(us["adv20_min"]):
                    s.name = sym
                    s.catalyst = "not_evaluated"
                    out.append(s)
                    continue
            pmd = self._premarket_data(sym, trade_date, cutoff)
            s.premarket = pmd.bars
            s.volume_source, s.volume_covered_until = pmd.volume_source, pmd.volume_covered_until
            pm = [b for b in s.premarket]
            if s.daily and pm:
                ch = pm[-1].close / s.daily[0].close - 1
                worth = D(us["premarket_change_min"]) <= ch <= D(us["premarket_change_max"])
            else:
                worth = False
            if not worth:
                s.catalyst = "not_evaluated"
            if worth:
                try:
                    info = self.yf.info(sym)
                    s.name, s.market_cap, s.sector, s.quote_type = info["name"], info["market_cap"], info["sector"], info["quote_type"]
                except ProviderError as exc:
                    self.log.append(f"info {sym}: {exc}")
                s.catalyst, s.catalyst_strong, s.catalyst_detail = self._catalyst(sym, trade_date, cutoff, params)
                try:
                    s.ex_div_or_split = self.yf.actions_on("US", sym, trade_date)
                except ProviderError:
                    pass
            out.append(s)
        if not self.finnhub.is_enabled():
            al.append(Alert("info", "PROVIDER_DISABLED", "Finnhub 未啟用，美股催化劑改用 yfinance 財報日與新聞關鍵字判斷。"))
        return out, al

    # ------------------------------------------------------------ both
    def intraday(self, market: str, symbol: str, d: str, interval: str) -> tuple[str, list[Bar]]:
        if market == "TW" and self.fugle.is_enabled():
            try:
                bars = self.fugle.candles(symbol, d, "1" if interval == "1m" else "5",
                                          today=self.now_fn().astimezone(cal.TAIPEI).date().isoformat())
                if bars:
                    return "fugle", bars
            except ProviderError as exc:
                self.log.append(f"fugle {symbol}: {exc}")
        try:
            bars = self.yf.intraday(market, symbol, d, interval)
            if bars:
                return "yfinance", bars
        except ProviderError as exc:
            self.log.append(f"yfinance {symbol} {interval}: {exc}")
        if market == "US" and self.alpaca.is_enabled():
            bars = self.alpaca.intraday(symbol, d, "1Min" if interval == "1m" else "5Min")
            return "alpaca", bars
        return "none", []

    def official_daily(self, market: str, symbol: str, d: str) -> tuple[str, DailyBar | None]:
        if market == "TW":
            try:
                b = self.twse.official_daily(symbol, d)
                if b is not None:
                    return "twse", b
            except ProviderError as exc:
                self.log.append(f"twse official {symbol}: {exc}")
        nxt = (date.fromisoformat(d) + timedelta(days=1)).isoformat()
        rows = [b for b in self.yf.daily(market, symbol, d, nxt) if b.date == d]
        if rows:
            return "yfinance", rows[0]
        if market == "US" and self.alpaca.is_enabled():
            return "alpaca", self.alpaca.daily(symbol, d)
        return "none", None

    def tw_volume_reference(self, symbol: str, d: str) -> TwVolumeReference | None:
        """Official TWSE volume references (shares) for the 1m completeness check (spec 7.4.3).
        Never raises: any provider failure is logged and yields None / missing parts."""
        try:
            q = self.twse.daily_quotes(d)
        except Exception as exc:  # noqa: BLE001 - reconciliation must never fail here
            self.log.append(f"twse MI_INDEX volume {symbol}: {exc}")
            return None
        raw = q[symbol][0].volume if q and symbol in q else None
        if raw is None:
            return None
        parts: dict[str, int | None] = {}
        for name, fn in (("block", self.twse.block_trade_shares), ("after_hours_fixed", self.twse.after_hours_fixed_shares),
                         ("odd_lot_intraday", self.twse.odd_lot_intraday_shares),
                         ("odd_lot_after_hours", self.twse.odd_lot_after_hours_shares)):
            try:
                m = fn(d)
            except Exception as exc:  # noqa: BLE001
                self.log.append(f"twse {name} {symbol}: {exc}")
                m = None
            parts[name] = None if m is None else int(m.get(symbol, 0))
        regular = raw - sum(parts.values()) if all(v is not None for v in parts.values()) else None
        return TwVolumeReference(int(raw), regular, parts)

    def engine_ref(self, market: str, symbol: str, trade_date: str, cutoff: datetime) -> dict | None:
        prev_d = cal.prev_trading_day(market, trade_date).isoformat()
        prev_close, name = None, ""
        if market == "TW":
            try:
                q = self.twse.daily_quotes(prev_d)
                if q and symbol in q:
                    prev_close, name = q[symbol][0].close, q[symbol][1]
            except ProviderError as exc:
                self.log.append(f"twse prev {symbol}: {exc}")
        if prev_close is None:
            try:
                start = (date.fromisoformat(trade_date) - timedelta(days=10)).isoformat()
                rows = daily_before(self.yf.daily(market, symbol, start, trade_date), trade_date)
                if rows:
                    prev_close = rows[0].close
            except ProviderError as exc:
                self.log.append(f"yf prev {symbol}: {exc}")
        if prev_close is None:
            return None
        ref = prev_close
        if market == "US":
            pm = self._premarket(symbol, trade_date, cutoff)
            pm = [b for b in pm if b.start >= cal.local_dt("US", trade_date, "04:00")]
            if pm:
                ref = pm[-1].close
        return {"prev_close": prev_close, "ref_price": ref, "name": name}
