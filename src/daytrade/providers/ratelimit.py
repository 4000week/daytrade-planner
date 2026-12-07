"""Simple per-provider rate limiting with injectable clock/sleep."""
from __future__ import annotations

import time
from typing import Callable


class RateLimiter:
    def __init__(self, min_interval: float, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep):
        self.min_interval = min_interval
        self.clock = clock
        self.sleep = sleep
        self._last: float | None = None

    def next_delay(self) -> float:
        """Seconds wait() would sleep right now (0 when a request may go immediately)."""
        if self._last is None:
            return 0.0
        return max(0.0, self.min_interval - (self.clock() - self._last))

    def wait(self) -> None:
        now = self.clock()
        if self._last is not None:
            delta = now - self._last
            if delta < self.min_interval:
                self.sleep(self.min_interval - delta)
        self._last = self.clock()


class PerMinuteLimiter(RateLimiter):
    def __init__(self, per_minute: int, **kw):
        super().__init__(60.0 / per_minute, **kw)
