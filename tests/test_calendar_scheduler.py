from datetime import date, datetime, time

from daytrade import calendar as cal
from daytrade import scheduler


def test_A17_us_schedule_across_dst_switch():
    """A17: US jobs keep New York wall time; Taipei time shifts by one hour across DST change."""
    spec = next(s for s in scheduler.SCHEDULE if s.name == "daytrade-us-notify-post")
    before = datetime(2026, 10, 29, 12, 0, tzinfo=cal.TAIPEI)   # EDT week
    f1 = scheduler.next_fire_time(spec, before)
    assert f1.astimezone(cal.NEW_YORK).time() == time(16, 25)
    assert f1.astimezone(cal.TAIPEI).time() == time(4, 25)
    after = datetime(2026, 11, 2, 12, 0, tzinfo=cal.TAIPEI)     # after 2026-11-01 switch (EST)
    f2 = scheduler.next_fire_time(spec, after)
    assert f2.astimezone(cal.NEW_YORK).time() == time(16, 25)
    assert f2.astimezone(cal.TAIPEI).time() == time(5, 25)
    pre = next(s for s in scheduler.SCHEDULE if s.name == "daytrade-us-notify-pre")
    assert scheduler.next_fire_time(pre, datetime(2026, 3, 6, 0, 0, tzinfo=cal.TAIPEI)).astimezone(cal.TAIPEI).time() == time(22, 21)
    assert scheduler.next_fire_time(pre, datetime(2026, 3, 10, 0, 0, tzinfo=cal.TAIPEI)).astimezone(cal.TAIPEI).time() == time(21, 21)


def test_schedule_names_prefixed_and_not_started():
    assert all(s.name.startswith("daytrade-") for s in scheduler.SCHEDULE)
    import threading
    assert threading.active_count() >= 1  # importing scheduler starts nothing
    names = [t.name for t in threading.enumerate()]
    assert not any("daytrade" in n for n in names)


def test_skips_holidays_and_weekends():
    spec = next(s for s in scheduler.SCHEDULE if s.name == "daytrade-us-lock")
    f = scheduler.next_fire_time(spec, datetime(2026, 11, 25, 23, 0, tzinfo=cal.NEW_YORK))
    assert f.date() == date(2026, 11, 27)   # Thanksgiving 11-26 skipped (half day still a trading day)
    tw = next(s for s in scheduler.SCHEDULE if s.name == "daytrade-tw-lock")
    f = scheduler.next_fire_time(tw, datetime(2026, 12, 4, 9, 0, tzinfo=cal.TAIPEI))
    assert f.date() == date(2026, 12, 7)


def test_nyse_calendar_rules():
    assert not cal.is_trading_day("US", "2026-11-26")
    assert cal.is_half_day("US", "2026-11-27") and cal.is_half_day("US", "2026-12-24")
    assert not cal.is_trading_day("US", "2026-04-03")   # Good Friday 2026
    assert not cal.is_trading_day("US", "2026-07-03")   # July 4 is Saturday -> observed Friday
    assert not cal.is_trading_day("US", "2027-06-18")   # Juneteenth Saturday -> Friday
    assert cal.session_bounds("US", "2026-11-27")[1].time() == time(13, 0)


def test_tw_calendar_and_override():
    assert not cal.is_trading_day("TW", "2026-10-09")
    assert cal.is_trading_day("TW", "2026-12-01")
    cal.set_override("TW", "2026-12-01", False)   # e.g. typhoon day
    assert not cal.is_trading_day("TW", "2026-12-01")
    assert cal.prev_trading_day("TW", "2026-12-02") == date(2026, 11, 30)
