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


def run_until_stopped(
    server: Server,
    reload_on_hangup: bool = False,
    on_signal: Callable[[str], bool] | None = None,
) -> int:
    """See :meth:`hallway.server.core.Server.run`."""
    # Python runs a signal handler only once the main thread executes Python
    # code again. A signal that arrives just before the thread blocks, or that
    # the system delivers to another thread, would go unnoticed. The wake-up
    # descriptor has no such gap: the number of the signal is written to it at
    # once, whatever the threads are doing.
    reader, writer = socket.socketpair()
    writer.setblocking(False)
    previous: dict[int, Any] = {}
    old_wakeup = -1
    if threading.current_thread() is threading.main_thread():
        old_wakeup = signal.set_wakeup_fd(writer.fileno(), warn_on_full_buffer=False)
        for name in ("SIGTERM", "SIGINT", "SIGHUP"):
            number = getattr(signal, name, None)
            if number is not None:
                previous[number] = signal.signal(number, lambda _number, _frame: None)
    finals = (lifecycle.STOPPED, lifecycle.FAILED)

    def wake(state: str) -> None:
        if state in finals:
            try:
                writer.send(b"\0")
            except OSError:
                pass  # full or closed: the loop is already awake or finished

    remove = server.lifecycle.on_change(wake)
    hangup = getattr(signal, "SIGHUP", None)
    stopping = False
    try:
        server.start()
        while server.state not in finals:
            number = reader.recv(1)[0]
            if number not in previous:
                continue  # woken up by a change of state, or an unrelated signal
            name = signal.Signals(number).name
            if not stopping and on_signal is not None and on_signal(name):
                continue
            if number == hangup and reload_on_hangup and not stopping:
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
        if previous:
            for number, handler in previous.items():
                signal.signal(number, handler)
            signal.set_wakeup_fd(old_wakeup)
        reader.close()
        writer.close()
    return 0 if server.state == lifecycle.STOPPED else 1


def _restart(server: Server) -> None:
    try:
        server.restart()
    except Exception:
        _log.exception("the restart failed")
