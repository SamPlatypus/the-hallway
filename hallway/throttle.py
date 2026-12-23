"""Limits how often something happens."""

from __future__ import annotations

import threading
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


class ClientThrottle:
    """Lets each client do something a number of times per minute.

    A few times more are possible in a short time. Safe to use from any thread.
    """

    def __init__(self, per_minute: int) -> None:
        self._interval = 60 / per_minute if per_minute else 0.0
        self._burst = max(5.0, per_minute / 4)
        self._lock = threading.Lock()
        self._clients: dict[str, Throttle] = {}

    def wait(self, client: str) -> float:
        """Take a turn. Returns 0, or how many seconds the client has to wait."""
        if not self._interval:
            return 0.0
        with self._lock:
            throttle = self._clients.get(client)
            if throttle is None:
                self._forget_idle()
                throttle = self._clients[client] = Throttle(self._interval, self._burst)
            return 0.0 if throttle.allows() else throttle.wait

    def _forget_idle(self) -> None:
        if len(self._clients) >= 100:
            for client, throttle in list(self._clients.items()):
                if throttle.is_unused:
                    del self._clients[client]
