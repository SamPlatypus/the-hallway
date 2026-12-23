"""Limits how often something happens."""

from __future__ import annotations

import time


class Throttle:
    """Lets a few things pass at once, but no flood.

    ``burst`` of them may come at the same time. After that, there is room for
    one more every ``interval`` seconds. Not safe for use by several threads.
    """

    __slots__ = ("_at", "_left", "burst", "interval")

    def __init__(self, interval: float, burst: float = 5.0) -> None:
        self.interval = interval
        self.burst = burst
        self._left = burst
        self._at = time.monotonic()

    def allows(self) -> bool:
        """Whether there is room for one more. If so, it is taken."""
        if self.interval <= 0:
            return True
        now = time.monotonic()
        self._left = min(self.burst, self._left + (now - self._at) / self.interval)
        self._at = now
        if self._left < 1:
            return False
        self._left -= 1
        return True

    @property
    def wait(self) -> float:
        """Seconds until there will be room again."""
        return max(0.0, (1 - self._left) * self.interval)

    @property
    def is_unused(self) -> bool:
        """Whether it has recovered completely, so that a new one would be the same."""
        return time.monotonic() - self._at >= (self.burst - self._left) * self.interval
