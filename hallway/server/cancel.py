"""Cancellation that reaches everything a request started."""

from __future__ import annotations

import threading

from .. import log
from ..errors import RequestCancelled

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable

_log = log.get("cancel")


class CancelToken:
    """Set once when a request is cancelled.

    Work that polls can check :attr:`cancelled` or sleep in :meth:`wait`. Work
    that blocks elsewhere, such as a tool running in another process, registers
    a callback with :meth:`on_cancel` that interrupts it.
    """

    __slots__ = ("_callbacks", "_event", "_lock", "reason")

    def __init__(self) -> None:
        self._event = threading.Event()
        self._lock = threading.Lock()
        self._callbacks: list[Callable[[], object]] = []
        self.reason: str | None = None

    @property
    def cancelled(self) -> bool:
        return self._event.is_set()

    def cancel(self, reason: str | None = None) -> bool:
        """Cancel. Returns False if that had already happened."""
        with self._lock:
            if self._event.is_set():
                return False
            self.reason = reason or "cancelled"
            self._event.set()
            callbacks, self._callbacks = self._callbacks, []
        for callback in callbacks:
            self._run(callback)
        return True

    def on_cancel(self, callback: Callable[[], object]) -> Callable[[], None]:
        """Call ``callback`` on cancellation, at once if it already happened.

        Returns a function that removes the callback again.
        """
        with self._lock:
            if not self._event.is_set():
                self._callbacks.append(callback)
                return lambda: self._discard(callback)
        self._run(callback)
        return lambda: None

    def wait(self, timeout: float | None = None) -> bool:
        """Sleep for up to ``timeout`` seconds. True if cancelled meanwhile."""
        return self._event.wait(timeout)

    def raise_if_cancelled(self) -> None:
        if self._event.is_set():
            raise RequestCancelled(self.reason or "cancelled")

    def _discard(self, callback: Callable[[], object]) -> None:
        with self._lock:
            try:
                self._callbacks.remove(callback)
            except ValueError:
                pass

    @staticmethod
    def _run(callback: Callable[[], object]) -> None:
        try:
            callback()
        except Exception:
            _log.exception("a cancellation callback failed")
