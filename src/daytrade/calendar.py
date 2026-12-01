"""Trading calendars and timezone helpers.

TW: weekends + built-in TWSE holiday list (overridable via `trading_calendar`
table rows or `set_override`). US: NYSE holiday rules computed in code
(incl. Good Friday, observed rules) + early-close (half-day) rules.
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

TZ = {"TW": ZoneInfo("Asia/Taipei"), "US": ZoneInfo("America/New_York")}
TAIPEI = TZ["TW"]
NEW_YORK = TZ["US"]

# Built-in TWSE market holidays (weekdays only). Best effort; verify yearly
# against the official TWSE announcement and override when it differs.
TW_HOLIDAYS: set[str] = {
    # 2025
    "2025-01-01", "2025-01-23", "2025-01-24", "2025-01-27", "2025-01-28", "2025-01-29",
    "2025-01-30", "2025-01-31", "2025-02-28", "2025-04-03", "2025-04-04", "2025-05-01",
    "2025-05-30", "2025-10-06", "2025-10-10",
    # 2026
    "2026-01-01", "2026-02-12", "2026-02-13", "2026-02-16", "2026-02-17", "2026-02-18",
    "2026-02-19", "2026-02-20", "2026-02-27", "2026-04-03", "2026-04-06", "2026-05-01",
    "2026-06-19", "2026-09-25", "2026-09-28", "2026-10-09", "2026-10-26", "2026-12-25",
    # 2027 (partial; extend when TWSE publishes the calendar)
    "2027-01-01",
}

SESSION = {
    "TW": (time(9, 0), time(13, 30)),
    "US": (time(9, 30), time(16, 0)),
}
US_HALF_DAY_CLOSE = time(13, 0)

_overrides: dict[tuple[str, str], dict] = {}


def set_override(market: str, d: str, is_trading_day: bool, is_half_day: bool = False) -> None:
    _overrides[(market, d)] = {"is_trading_day": is_trading_day, "is_half_day": is_half_day}


def clear_overrides() -> None:
    _overrides.clear()


def load_overrides_from_db(conn) -> int:
    n = 0
    for r in conn.execute("SELECT market, date, is_trading_day, is_half_day FROM trading_calendar"):
        set_override(r[0], r[1], bool(r[2]), bool(r[3]))
        n += 1
    return n


def _d(x) -> date:
    if isinstance(x, date) and not isinstance(x, datetime):
        return x
    if isinstance(x, datetime):
        return x.date()
    return date.fromisoformat(str(x))


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    d = date(year, month, 1)
    while d.weekday() != weekday:
        d += timedelta(days=1)
    return d + timedelta(weeks=n - 1)


def _last_weekday(year: int, month: int, weekday: int) -> date:
    d = date(year, month + 1, 1) - timedelta(days=1) if month < 12 else date(year, 12, 31)
    while d.weekday() != weekday:
        d -= timedelta(days=1)
    return d


def _easter(year: int) -> date:
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l_ = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l_) // 451
    month = (h + l_ - 7 * m + 114) // 31
    day = ((h + l_ - 7 * m + 114) % 31) + 1
    return date(year, month, day)


def _observed(d: date) -> date | None:
    if d.weekday() == 5:
        return d - timedelta(days=1)
    if d.weekday() == 6:
        return d + timedelta(days=1)
    return d


def nyse_holidays(year: int) -> set[date]:
    hs: set[date] = set()
    ny = date(year, 1, 1)
    if ny.weekday() == 6:
        hs.add(ny + timedelta(days=1))
    elif ny.weekday() != 5:  # Saturday New Year: NYSE does not close Dec 31
        hs.add(ny)
    hs.add(_nth_weekday(year, 1, 0, 3))   # MLK
    hs.add(_nth_weekday(year, 2, 0, 3))   # Presidents
    hs.add(_easter(year) - timedelta(days=2))  # Good Friday
    hs.add(_last_weekday(year, 5, 0))     # Memorial
    if year >= 2022:
        hs.add(_observed(date(year, 6, 19)))
    hs.add(_observed(date(year, 7, 4)))
    hs.add(_nth_weekday(year, 9, 0, 1))   # Labor
    hs.add(_nth_weekday(year, 11, 3, 4))  # Thanksgiving
    hs.add(_observed(date(year, 12, 25)))
    return hs


def nyse_half_days(year: int) -> set[date]:
    hs: set[date] = set()
    hol = nyse_holidays(year)
    jul3 = date(year, 7, 3)
    if jul3.weekday() < 5 and jul3 not in hol and date(year, 7, 4).weekday() < 5:
        hs.add(jul3)
    hs.add(_nth_weekday(year, 11, 3, 4) + timedelta(days=1))
    xmas_eve = date(year, 12, 24)
    if xmas_eve.weekday() < 5 and xmas_eve not in hol:
        hs.add(xmas_eve)
    return hs


def is_trading_day(market: str, d) -> bool:
    d = _d(d)
    ov = _overrides.get((market, d.isoformat()))
    if ov is not None:
        return ov["is_trading_day"]
    if d.weekday() >= 5:
        return False
    if market == "TW":
        return d.isoformat() not in TW_HOLIDAYS
    if market == "US":
        return d not in nyse_holidays(d.year)
    raise ValueError(market)


def is_half_day(market: str, d) -> bool:
    d = _d(d)
    ov = _overrides.get((market, d.isoformat()))
    if ov is not None:
        return ov["is_half_day"]
    if market == "US":
        return is_trading_day(market, d) and d in nyse_half_days(d.year)
    return False


def session_bounds(market: str, d) -> tuple[datetime, datetime]:
    d = _d(d)
    o, c = SESSION[market]
    if market == "US" and is_half_day(market, d):
        c = US_HALF_DAY_CLOSE
    return (datetime.combine(d, o, tzinfo=TZ[market]), datetime.combine(d, c, tzinfo=TZ[market]))


def prev_trading_day(market: str, d) -> date:
    d = _d(d) - timedelta(days=1)
    while not is_trading_day(market, d):
        d -= timedelta(days=1)
    return d


def next_trading_day(market: str, d) -> date:
    d = _d(d) + timedelta(days=1)
    while not is_trading_day(market, d):
        d += timedelta(days=1)
    return d


def trading_days_back(market: str, d, n: int, include: bool = False) -> list[date]:
    """n trading days strictly before d (or including d), newest first."""
    out = []
    cur = _d(d)
    if include and is_trading_day(market, cur):
        out.append(cur)
    while len(out) < n:
        cur = prev_trading_day(market, cur)
        out.append(cur)
    return out


def trading_days_between(market: str, start, end) -> list[date]:
    s, e = _d(start), _d(end)
    out = []
    while s <= e:
        if is_trading_day(market, s):
            out.append(s)
        s += timedelta(days=1)
    return out


def local_dt(market: str, d, hhmm: str) -> datetime:
    h, m = hhmm.split(":")
    return datetime.combine(_d(d), time(int(h), int(m)), tzinfo=TZ[market])


def to_market(market: str, dt: datetime) -> datetime:
    return dt.astimezone(TZ[market])


def market_today(market: str, now: datetime) -> date:
    return now.astimezone(TZ[market]).date()


WEEKDAY_ZH = "一二三四五六日"


def weekday_zh(d) -> str:
    return WEEKDAY_ZH[_d(d).weekday()]
