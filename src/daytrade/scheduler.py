"""Schedule DEFINITIONS only (spec chapter 9). Nothing here starts a scheduler,
daemon, cron entry or background thread. Each job is bound to its market's IANA
timezone; DST is handled by zoneinfo (never hard-coded UTC offsets)."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from daytrade import calendar as cal


@dataclass(frozen=True)
class JobSpec:
    name: str            # always starts with 'daytrade-'
    market: str          # TW | US | ALL
    job_type: str
    tz: str
    at: time
    weekday: int | None = None   # weekly jobs (5 = Saturday)
    trading_days_only: bool = True


SCHEDULE: tuple[JobSpec, ...] = (
    JobSpec("daytrade-tw-prepare", "TW", "prepare", "Asia/Taipei", time(7, 30)),
    JobSpec("daytrade-tw-lock", "TW", "lock", "Asia/Taipei", time(8, 30)),
    JobSpec("daytrade-tw-notify-pre", "TW", "notify_pre", "Asia/Taipei", time(8, 35)),
    JobSpec("daytrade-tw-reconcile", "TW", "reconcile", "Asia/Taipei", time(14, 30)),
    JobSpec("daytrade-tw-notify-post", "TW", "notify_post", "Asia/Taipei", time(14, 35)),
    JobSpec("daytrade-us-prepare", "US", "prepare", "America/New_York", time(8, 45)),
    JobSpec("daytrade-us-lock", "US", "lock", "America/New_York", time(9, 20)),
    JobSpec("daytrade-us-notify-pre", "US", "notify_pre", "America/New_York", time(9, 21)),
    JobSpec("daytrade-us-reconcile", "US", "reconcile", "America/New_York", time(16, 20)),
    JobSpec("daytrade-us-notify-post", "US", "notify_post", "America/New_York", time(16, 25)),
    JobSpec("daytrade-weekly-report", "ALL", "weekly", "Asia/Taipei", time(10, 0), weekday=5,
            trading_days_only=False),
)

RETRY_UNTIL = {
    "daytrade-tw-prepare": (time(8, 20), 10), "daytrade-tw-lock": (time(8, 45), 5),
    "daytrade-tw-notify-pre": (time(8, 55), 5), "daytrade-tw-reconcile": (time(18, 0), 30),
    "daytrade-tw-notify-post": (time(21, 0), 15), "daytrade-us-reconcile": (time(20, 0), 30),
}


def next_fire_time(spec: JobSpec, after: datetime) -> datetime:
    """Next trigger strictly after `after` (aware), in the job's own timezone."""
    tz = ZoneInfo(spec.tz)
    local = after.astimezone(tz)
    d = local.date()
    for _ in range(400):
        cand = datetime.combine(d, spec.at, tzinfo=tz)
        ok = cand > after
        if spec.weekday is not None:
            ok = ok and d.weekday() == spec.weekday
        if spec.trading_days_only and spec.market in ("TW", "US"):
            ok = ok and cal.is_trading_day(spec.market, d)
        if ok:
            return cand
        d += timedelta(days=1)
    raise RuntimeError("no fire time within 400 days")


def trade_date_for(spec: JobSpec, fire: datetime) -> str:
    return fire.astimezone(ZoneInfo(spec.tz)).date().isoformat()


def describe(after: datetime) -> list[dict]:
    out = []
    for s in SCHEDULE:
        nf = next_fire_time(s, after)
        out.append({"name": s.name, "timezone": s.tz, "local_time": s.at.strftime("%H:%M"),
                    "next_fire_local": nf.isoformat(), "next_fire_taipei": nf.astimezone(cal.TAIPEI).isoformat()})
    return out
