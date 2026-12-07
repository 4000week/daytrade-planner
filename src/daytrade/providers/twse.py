"""TWSE (證交所) read-only data adapter: full-market daily quotes (MI_INDEX), T86,
day-trade eligible list (TWTB4U), disposition / attention announcements, ex-rights,
industry codes. 2–3 s request spacing, retries with backoff, raw snapshots."""
from __future__ import annotations

import functools
import re
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation

from daytrade import calendar as cal
from daytrade.providers.base import HttpClient, ProviderError
from daytrade.providers.ratelimit import RateLimiter
from daytrade.types import DailyBar

RWD = "https://www.twse.com.tw/rwd/zh"
LEGACY = "https://www.twse.com.tw"
OPENAPI = "https://openapi.twse.com.tw/v1"


def roc_to_iso(s: str) -> str | None:
    s = (s or "").strip()
    m = re.match(r"^(\d{2,3})[/年.](\d{1,2})[/月.](\d{1,2})", s)
    if m:
        y, mo, d = int(m.group(1)) + 1911, int(m.group(2)), int(m.group(3))
        return date(y, mo, d).isoformat()
    m = re.match(r"^(\d{3})(\d{2})(\d{2})$", s)
    if m:
        return date(int(m.group(1)) + 1911, int(m.group(2)), int(m.group(3))).isoformat()
    m = re.match(r"^(\d{4})(\d{2})(\d{2})$", s)
    if m:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3))).isoformat()
    return None


def num(s) -> Decimal | None:
    if s is None:
        return None
    t = re.sub(r"<[^>]+>", "", str(s)).replace(",", "").strip()
    if t in ("", "--", "---", "-", "X"):
        return None
    try:
        return Decimal(t)
    except InvalidOperation:
        return None


def ymd(d: str) -> str:
    return d.replace("-", "")


def forget_unusable(fn):
    """A list fetcher that returns None got an unusable answer (wrong date, stat != OK, not yet
    published). Evict what it fetched so an application-level retry asks the server again
    instead of replaying the same cached answer (memory and raw_source_snapshot cache)."""
    @functools.wraps(fn)
    def wrapper(self, *args, **kwargs):
        self._touched = []
        result = fn(self, *args, **kwargs)
        if result is None:
            for key in self._touched:
                self._mem.pop(key, None)
                self._refetch.add(key)
        return result
    return wrapper


class TwseProvider:
    name = "twse"

    def __init__(self, http: HttpClient | None = None, raw=None, today: str | None = None):
        self.http = http or HttpClient(limiter=RateLimiter(2.5), backoff=4.0, max_attempts=5)
        self.raw = raw          # object with get(provider, dataset, as_of) / put(...)
        self.today = today or datetime.now(cal.TAIPEI).date().isoformat()
        self._mem: dict = {}
        self._refetch: set = set()   # keys whose cached answer was unusable: skip both caches once
        self._touched: list = []
        self.errors: list[str] = []

    def is_enabled(self) -> bool:
        return True

    # ------------------------------------------------------------ fetch + cache
    def _fetch(self, dataset: str, as_of: str, url: str, params: dict | None = None, cacheable: bool = True):
        key = (dataset, as_of)
        self._touched.append(key)
        if key in self._mem:
            return self._mem[key]
        if self.raw is not None and cacheable and key not in self._refetch:
            hit = self.raw.get(self.name, dataset, as_of)
            if hit is not None:
                self._mem[key] = hit
                return hit
        data = self.http.get_json(url, params=params)
        self._refetch.discard(key)
        if self.raw is not None:
            self.raw.put(self.name, dataset, as_of, data)
        self._mem[key] = data
        return data

    # ------------------------------------------------------------ daily quotes
    def daily_quotes(self, d: str) -> dict[str, tuple[DailyBar, str]] | None:
        """Full-market daily OHLCV for date d; None when TWSE has no data (non-trading day)."""
        data = self._fetch("MI_INDEX", d, f"{RWD}/afterTrading/MI_INDEX",
                           {"date": ymd(d), "type": "ALLBUT0999", "response": "json"},
                           cacheable=d < self.today)
        if not isinstance(data, dict) or data.get("stat") != "OK":
            return None
        table = None
        for t in data.get("tables", []):
            f = t.get("fields") or []
            if "證券代號" in f and "收盤價" in f and "開盤價" in f:
                table = t
                break
        if table is None or not table.get("data"):
            return None
        f = table["fields"]
        ix = {k: f.index(k) for k in ("證券代號", "證券名稱", "成交股數", "成交金額", "開盤價", "最高價", "最低價", "收盤價")}
        out = {}
        for row in table["data"]:
            sym = str(row[ix["證券代號"]]).strip()
            vol = num(row[ix["成交股數"]])
            bar = DailyBar(d, num(row[ix["開盤價"]]), num(row[ix["最高價"]]), num(row[ix["最低價"]]),
                           num(row[ix["收盤價"]]), None if vol is None else int(vol), num(row[ix["成交金額"]]),
                           halted=num(row[ix["收盤價"]]) is None)
            out[sym] = (bar, str(row[ix["證券名稱"]]).strip())
        return out

    def history(self, trade_date: str, n_days: int = 21) -> tuple[dict[str, list[DailyBar]], dict[str, str], list[str]]:
        """n_days of full-market daily bars strictly before trade_date (look-ahead safe).
        Returns (symbol -> bars newest first, names, dates used newest first)."""
        hist: dict[str, list[DailyBar]] = {}
        names: dict[str, str] = {}
        used: list[str] = []
        cur = date.fromisoformat(trade_date)
        tries = 0
        while len(used) < n_days and tries < n_days + 15:
            cur = cal.prev_trading_day("TW", cur)
            tries += 1
            q = self.daily_quotes(cur.isoformat())
            if q is None:
                continue  # unlisted holiday
            used.append(cur.isoformat())
            for sym, (bar, name) in q.items():
                hist.setdefault(sym, []).append(bar)
                names.setdefault(sym, name)
        if len(used) < n_days:
            raise ProviderError(f"only {len(used)} TWSE trading days available")
        return hist, names, used

    # ------------------------------------------------------------ T86
    def t86(self, d: str) -> dict[str, tuple[int, int]] | None:
        data = self._fetch("T86", d, f"{RWD}/fund/T86",
                           {"date": ymd(d), "selectType": "ALLBUT0999", "response": "json"}, cacheable=d < self.today)
        if not isinstance(data, dict) or data.get("stat") != "OK" or not data.get("data"):
            return None
        f = data["fields"]
        i_sym = f.index("證券代號")
        i_f1 = f.index("外陸資買賣超股數(不含外資自營商)")
        i_f2 = f.index("外資自營商買賣超股數")
        i_t = f.index("投信買賣超股數")
        out = {}
        for row in data["data"]:
            out[str(row[i_sym]).strip()] = (int(num(row[i_f1]) or 0) + int(num(row[i_f2]) or 0),
                                            int(num(row[i_t]) or 0))
        return out

    # ------------------------------------------------------------ lists
    @forget_unusable
    def daytrade_list(self, trade_date: str) -> tuple[set[str], set[str]] | None:
        """Day-trade eligible symbols for trade_date (TW-H1) and suspended set."""
        if trade_date >= self.today:
            data = self._fetch("TWTB4U_open", trade_date, f"{OPENAPI}/exchangeReport/TWTB4U", cacheable=False)
            if not isinstance(data, list) or not data:
                return None
            if roc_to_iso(str(data[0].get("Date", ""))) not in (trade_date, None):
                return None  # stale list: never use an outdated list
            ok = {str(r["Code"]).strip() for r in data}
            susp = {str(r["Code"]).strip() for r in data if str(r.get("Suspension", "")).strip()}
            return ok, susp
        try:
            data = self._fetch("TWTB4U", trade_date, f"{LEGACY}/exchangeReport/TWTB4U",
                               {"response": "json", "date": ymd(trade_date), "selectType": "All"})
        except ProviderError:
            data = self._fetch("TWTB4U", trade_date, f"{RWD}/afterTrading/TWTB4U",
                               {"date": ymd(trade_date), "selectType": "All", "response": "json"})
        if not isinstance(data, dict) or data.get("stat") != "OK":
            return None
        for t in data.get("tables", []):
            f = t.get("fields") or []
            if "證券代號" in f and t.get("data"):
                i = f.index("證券代號")
                j = next((k for k, x in enumerate(f) if "暫停" in x), None)
                ok = {str(r[i]).strip() for r in t["data"]}
                susp = {str(r[i]).strip() for r in t["data"] if j is not None and str(r[j]).strip()}
                return ok, susp
        return None

    @forget_unusable
    def punish_set(self, trade_date: str) -> set[str] | None:
        """Stocks under disposition on trade_date (announced before trade_date)."""
        prev = cal.prev_trading_day("TW", trade_date).isoformat()
        start = (date.fromisoformat(trade_date) - timedelta(days=45)).isoformat()
        data = self._fetch("punish", f"{start}~{prev}", f"{RWD}/announcement/punish",
                           {"querytype": "1", "startDate": ymd(start), "endDate": ymd(prev), "response": "json"},
                           cacheable=prev < self.today)
        if not isinstance(data, dict) or data.get("stat") != "OK":
            return None
        f = data.get("fields") or []
        try:
            i_sym = f.index("證券代號")
            i_rng = next(k for k, x in enumerate(f) if "起迄" in x)
        except (ValueError, StopIteration):
            return None
        out = set()
        for row in data.get("data") or []:
            parts = re.split(r"[～~]", str(row[i_rng]))
            if len(parts) == 2:
                a, b = roc_to_iso(parts[0]), roc_to_iso(parts[1])
                if a and b and a <= trade_date <= b:
                    out.add(str(row[i_sym]).strip())
        return out

    @forget_unusable
    def notice_set(self, trade_date: str) -> set[str] | None:
        """Attention stocks announced on the previous trading day (d1)."""
        d1 = cal.prev_trading_day("TW", trade_date).isoformat()
        data = self._fetch("notice", d1, f"{RWD}/announcement/notice",
                           {"querytype": "1", "startDate": ymd(d1), "endDate": ymd(d1), "response": "json"},
                           cacheable=d1 < self.today)
        if not isinstance(data, dict) or data.get("stat") != "OK":
            return None
        f = data.get("fields") or []
        if "證券代號" not in f:
            return set()
        i = f.index("證券代號")
        return {str(r[i]).strip() for r in data.get("data") or []}

    @forget_unusable
    def exright_set(self, trade_date: str) -> set[str] | None:
        """Stocks going ex-rights/ex-dividend on trade_date."""
        if trade_date >= self.today:
            data = self._fetch("TWT48U", trade_date, f"{RWD}/exRight/TWT48U", {"response": "json"}, cacheable=False)
        else:
            data = self._fetch("TWT49U", trade_date, f"{RWD}/exRight/TWT49U",
                               {"startDate": ymd(trade_date), "endDate": ymd(trade_date), "response": "json"})
        if not isinstance(data, dict):
            return None
        if data.get("stat") != "OK":
            # "no data" answers are a valid empty set; only transport errors raise
            return set() if "沒有" in str(data.get("stat", "")) else None
        f = data.get("fields") or []
        i_sym = next((k for k, x in enumerate(f) if "代號" in x), None)
        i_dt = next((k for k, x in enumerate(f) if "日期" in x), None)
        if i_sym is None:
            return None
        out = set()
        for r in data.get("data") or []:
            d = roc_to_iso(str(r[i_dt])) if i_dt is not None else trade_date
            if d == trade_date:
                out.add(str(r[i_sym]).strip())
        return out

    def industry(self) -> dict[str, str] | None:
        data = self._fetch("t187ap03_L", self.today, f"{OPENAPI}/opendata/t187ap03_L")
        if not isinstance(data, list) or not data:
            return None
        return {str(r.get("公司代號", "")).strip(): str(r.get("產業別", "")).strip() for r in data
                if r.get("公司代號")}

    # ------------------------------------------------------------ volume breakdown (1m completeness check)
    @staticmethod
    def _parse_symbol_volume(data, vol_field: str, multiplier: int) -> dict[str, int] | None:
        """None = not yet published (not a dict, stat != OK, or no table whose fields contain
        證券代號 and vol_field). stat OK with an empty data list = published, all zero -> {}."""
        if not isinstance(data, dict) or data.get("stat") != "OK":
            return None
        tables = [t for t in (data.get("tables") or []) if isinstance(t, dict)]
        if data.get("fields"):
            tables.append({"fields": data.get("fields"), "data": data.get("data")})
        for t in tables:
            f = t.get("fields") or []
            if "證券代號" in f and vol_field in f:
                i_sym, i_vol = f.index("證券代號"), f.index(vol_field)
                out: dict[str, int] = {}
                for row in t.get("data") or []:
                    sym = str(row[i_sym]).strip()
                    v = num(row[i_vol])
                    out[sym] = out.get(sym, 0) + (0 if v is None else int(v) * multiplier)
                return out
        return None

    def _symbol_volume(self, dataset: str, path: str, d: str, select_type: str, vol_field: str,
                       multiplier: int = 1) -> dict[str, int] | None:
        """Per-symbol summed volume (shares) from a TWSE afterTrading/block table.
        None = not yet published; a symbol missing from a published table (including a
        published empty table, e.g. a day without any block trade) means 0. Rows for the
        same symbol are summed."""
        key = (dataset, d)
        parsed = self._parse_symbol_volume(self._mem.get(key), vol_field, multiplier)
        if parsed is None and self.raw is not None and d < self.today:
            parsed = self._parse_symbol_volume(self.raw.get(self.name, dataset, d), vol_field, multiplier)
        if parsed is None:
            # an early "not yet published" answer is never trusted from cache: ask again
            self._mem.pop(key, None)
            data = self._fetch(dataset, d, f"{RWD}/{path}",
                               {"date": ymd(d), "selectType": select_type, "response": "json"}, cacheable=False)
            parsed = self._parse_symbol_volume(data, vol_field, multiplier)
            if parsed is None:
                self._mem.pop(key, None)
        return parsed

    def block_trade_shares(self, d: str) -> dict[str, int] | None:
        """鉅額交易（BFIAUU）成交股數."""
        return self._symbol_volume("BFIAUU", "block/BFIAUU", d, "S", "成交股數")

    def after_hours_fixed_shares(self, d: str) -> dict[str, int] | None:
        """盤後定價交易（BFT41U）成交數量，單位為張，換算成股."""
        return self._symbol_volume("BFT41U", "afterTrading/BFT41U", d, "ALL", "成交數量", multiplier=1000)

    def odd_lot_intraday_shares(self, d: str) -> dict[str, int] | None:
        """盤中零股（TWTC7U）成交股數."""
        return self._symbol_volume("TWTC7U", "afterTrading/TWTC7U", d, "ALL", "成交股數")

    def odd_lot_after_hours_shares(self, d: str) -> dict[str, int] | None:
        """盤後零股（TWT53U）成交股數."""
        return self._symbol_volume("TWT53U", "afterTrading/TWT53U", d, "ALL", "成交股數")

    def official_daily(self, symbol: str, d: str) -> DailyBar | None:
        q = self.daily_quotes(d)
        if q is None or symbol not in q:
            return None
        return q[symbol][0]
