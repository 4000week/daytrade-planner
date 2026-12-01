"""Notifier interface and message model (spec 10.1) + silent rules (spec 10.5)."""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import datetime, time
from typing import Protocol
from zoneinfo import ZoneInfo


@dataclass
class NotificationMessage:
    dedupe_key: str
    kind: str                 # pre_market | post_market | weekly | alert | no_trade
    market: str               # TW | US | ALL
    title: str
    body_blocks: list[dict] = field(default_factory=list)
    silent: bool = False
    priority: str = "normal"  # normal | high

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False)

    @staticmethod
    def from_json(s: str) -> "NotificationMessage":
        d = json.loads(s)
        d.pop("sent_parts", None)
        return NotificationMessage(**d)


@dataclass
class DeliveryResult:
    ok: bool
    provider_message_id: str | None = None
    error: str | None = None
    retryable: bool = False
    error_code: str | None = None
    sent_parts: int = 0
    attempts: int = 0


class Notifier(Protocol):
    name: str

    def send(self, message: NotificationMessage, silent: bool, start_part: int = 0) -> DeliveryResult: ...

    def preview(self, message: NotificationMessage, silent: bool) -> dict: ...


def parse_quiet_hours(spec: str) -> tuple[time, time, ZoneInfo]:
    rng, _, tzname = spec.partition("@")
    a, _, b = rng.partition("-")
    ha, ma = a.split(":")
    hb, mb = b.split(":")
    return time(int(ha), int(ma)), time(int(hb), int(mb)), ZoneInfo(tzname or "Asia/Taipei")


def compute_silent(market: str, kind: str, now: datetime, quiet_hours: str = "00:00-07:30@Asia/Taipei",
                   us_post_market_silent: bool = True, requested: bool = False) -> bool:
    """Rules in order: (1) US post_market -> True; (2) Taipei quiet hours -> True; (3) False.
    A caller may request silent=True but can never force False over a rule."""
    if market == "US" and kind == "post_market" and us_post_market_silent:
        return True
    start, end, tz = parse_quiet_hours(quiet_hours)
    local = now.astimezone(tz).time()
    if start <= local < end:
        return True
    return bool(requested)
