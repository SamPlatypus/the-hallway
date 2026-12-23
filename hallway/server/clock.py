"""The time that a request takes, without the time that does not count."""

from __future__ import annotations

import threading
import time


class Clock:
    """Stands still while the user or a language model thinks.

    Everything that works on a request looks at the same clock. So if a prompt
    calls a tool, and the tool asks the user something, neither of them runs out
    of time.
    """

    __slots__ = ("_lock", "_since", "_stood", "_waiting")

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._waiting = 0  # how many threads wait for somebody
        self._since = 0.0  # when the first of them began to
        self._stood = 0.0

    def now(self) -> float:
        """Like ``time.monotonic``, but only for comparing with itself."""
        with self._lock:
            return (self._since if self._waiting else time.monotonic()) - self._stood

    @property
    def stood(self) -> float:
        """How many seconds it has been standing still, except for right now."""
        with self._lock:
            return self._stood

    def pause(self) -> None:
        with self._lock:
            if not self._waiting:
                self._since = time.monotonic()
            self._waiting += 1

    def resume(self) -> None:
        """Must follow every call of :meth:`pause`."""
        with self._lock:
            self._waiting -= 1
            if not self._waiting:
                self._stood += time.monotonic() - self._since
