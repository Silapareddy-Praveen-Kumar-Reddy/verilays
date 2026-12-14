"""Spacing for reads against a team's live systems, so a look-back never floods them."""
import time

DEFAULT_RATE = 5.0


class RateLimiter:
    def __init__(self, per_second=DEFAULT_RATE):
        self._min_interval = (1.0 / per_second) if per_second and per_second > 0 else 0.0
        self._last = 0.0

    def wait(self):
        if self._min_interval <= 0:
            return
        now = time.monotonic()
        delay = self._min_interval - (now - self._last)
        if delay > 0:
            time.sleep(delay)
        self._last = time.monotonic()
