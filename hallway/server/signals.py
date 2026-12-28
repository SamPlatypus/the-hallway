"""Running a server as the main program: signals and exit codes."""

from __future__ import annotations

import os
import signal
import socket
import threading

from .. import log
from . import lifecycle

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable
    from typing import Any

    from .core import Server

_log = log.get("server")


class Bell:
    """Lets the main thread sleep until a signal comes.

    Python runs a signal handler only once the main thread executes Python code
    again. A signal that arrives just before the thread blocks, or that the system
    delivers to another thread, would go unnoticed. The wake-up descriptor has no
    such gap: the number of the signal is written to it at once, whatever the
    threads are doing.

    The signals with these ``names`` do nothing else than to end :meth:`wait`. All
    others do so as well if they have a handler, which runs right after that. So
    none of these signals can interrupt the program at a moment when that would do
    harm. If nobody is waiting, the next :meth:`wait` returns at once.
    """

    def __init__(self, *names: str) -> None:
        self.signals = [getattr(signal, name) for name in names if hasattr(signal, name)]
        self._reader, self._writer = socket.socketpair()
        self._writer.setblocking(False)
        self._before: dict[int, Any] = {}
        self._old: int | None = None

    def __enter__(self) -> Bell:
        if threading.current_thread() is threading.main_thread():
            number = self._writer.fileno()
            self._old = signal.set_wakeup_fd(number, warn_on_full_buffer=False)
            for each in self.signals:
                self._before[each] = signal.signal(each, lambda _number, _frame: None)
        return self

    def __exit__(self, *_: object) -> None:
        for each, handler in self._before.items():
            signal.signal(each, handler)
        if self._old is not None:
            signal.set_wakeup_fd(self._old)
        self._reader.close()
        self._writer.close()

    def wait(self, seconds: float | None = None) -> int:
        """Sleep. Returns the number of the signal, or 0 if somebody has rung or time is up."""
        self._reader.settimeout(seconds)
        try:
            return self._reader.recv(1)[0]
        except (TimeoutError, BlockingIOError):
            return 0

    def ring(self) -> None:
        """End :meth:`wait` without a signal. Any thread may do that."""
        try:
            self._writer.send(b"\0")
        except OSError:
            pass  # full or closed: the loop is already awake or finished


def run_until_stopped(
    server: Server,
    reload_on_hangup: bool = False,
    on_signal: Callable[[str], bool] | None = None,
) -> int:
    """See :meth:`hallway.server.core.Server.run`."""
    finals = (lifecycle.STOPPED, lifecycle.FAILED)
    stopping = False
    with Bell("SIGTERM", "SIGINT", "SIGHUP") as bell:

        def changed(state: str) -> None:
            if state in finals:
                bell.ring()

        remove = server.lifecycle.on_change(changed)
        try:
            server.start()
            while server.state not in finals:
                number = bell.wait()
                if number not in bell.signals:
                    continue  # woken up by a change of state, or an unrelated signal
                name = signal.Signals(number).name
                if not stopping and on_signal is not None and on_signal(name):
                    continue
                if name == "SIGHUP" and reload_on_hangup and not stopping:
                    _log.info("restarting (%s)", name)
                    threading.Thread(target=_restart, args=(server,), daemon=True).start()
                elif not stopping:
                    stopping = True
                    server.request_stop(name)
                else:
                    _log.warning("second %s: exiting at once", name)
                    os._exit(128 + number)
        finally:
            remove()
    return 0 if server.state == lifecycle.STOPPED else 1


def _restart(server: Server) -> None:
    try:
        server.restart()
    except Exception:
        _log.exception("the restart failed")
