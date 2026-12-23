"""Server states, and starting and stopping the parts of a server in order."""

from __future__ import annotations

import threading

from .. import log
from ..errors import LifecycleError

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable, Iterable
    from typing import Any

_log = log.get("lifecycle")

CREATED = "created"
STARTING = "starting"
RUNNING = "running"
DRAINING = "draining"
STOPPED = "stopped"
FAILED = "failed"

_ALLOWED = {
    CREATED: {STARTING},
    STARTING: {RUNNING, FAILED, STOPPED},
    RUNNING: {DRAINING},
    # A restart goes from draining back to starting.
    DRAINING: {STARTING, STOPPED, FAILED},
    STOPPED: {STARTING},
    FAILED: {STARTING},
}


class Lifecycle:
    """A state machine that other threads can observe and wait for."""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._state = CREATED
        self._listeners: list[Callable[[str], object]] = []
        self.error: BaseException | None = None

    @property
    def state(self) -> str:
        return self._state

    def advance(self, new: str, error: BaseException | None = None) -> None:
        with self._cond:
            if new not in _ALLOWED[self._state]:
                raise LifecycleError(f"cannot go from {self._state} to {new}")
            _log.debug("%s -> %s", self._state, new)
            self._state = new
            self.error = error
            listeners = list(self._listeners)
            self._cond.notify_all()
        for listener in listeners:
            try:
                listener(new)
            except Exception:
                _log.exception("a lifecycle listener failed")

    def on_change(self, listener: Callable[[str], object]) -> Callable[[], None]:
        """Call ``listener(state)`` after every change. Returns a remover."""
        with self._cond:
            self._listeners.append(listener)

        def remove() -> None:
            with self._cond:
                if listener in self._listeners:
                    self._listeners.remove(listener)

        return remove

    def wait_for(self, *states: str, timeout: float | None = None) -> bool:
        """Block until one of ``states`` is reached. False on timeout."""
        with self._cond:
            return self._cond.wait_for(lambda: self._state in states, timeout)


def start_all(components: Iterable[Any], start: Callable[[Any], object]) -> list[Any]:
    """Start components in order. If one fails, stop the others and re-raise."""
    started: list[Any] = []
    for component in components:
        try:
            start(component)
        except BaseException:
            _log.error("%s failed to start", describe(component))
            stop_all(started)
            raise
        started.append(component)
    return started


def stop_all(components: Iterable[Any]) -> None:
    """Stop components in reverse order. One failure does not stop the rest."""
    for component in reversed(list(components)):
        stop = getattr(component, "stop", None)
        if stop is None:
            continue
        try:
            stop()
        except Exception:
            _log.exception("%s failed to stop cleanly", describe(component))


def describe(component: Any) -> str:
    return str(getattr(component, "name", None) or type(component).__name__)
