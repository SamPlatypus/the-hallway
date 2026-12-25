"""Hearing about changes in directories.

Linux and Android report them (*inotify*), so waiting costs nothing. Python has
no function for that, but the C library is easy to call. Elsewhere, or if it is
not available, the directories are looked at every few seconds.
"""

from __future__ import annotations

import os
import selectors
import sys

from .. import log

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable
    from typing import Any

    from ..transport.reactor import Reactor, Timer

_log = log.get("registry")

POLL_SECONDS = 3.0
#: Changes come in groups: an editor writes, renames and deletes files. Wait
#: until there was none for this long.
SETTLE_SECONDS = 0.1

# From <sys/inotify.h>: written and closed, moved away, moved here, created,
# deleted, the directory itself deleted, itself moved, only directories.
_EVENTS = 0x8 | 0x40 | 0x80 | 0x100 | 0x200 | 0x400 | 0x800 | 0x1000000


class Watcher:
    """Calls ``callback`` on the reactor thread soon after something changed.

    It also does so once it has begun, because something may have changed just
    before. When it polls, it cannot tell, and calls every time.
    """

    def __init__(
        self,
        reactor: Reactor,
        callback: Callable[[], object],
        *,
        settle_seconds: float = SETTLE_SECONDS,
    ) -> None:
        self._reactor = reactor
        self._callback = callback
        self._settle_seconds = settle_seconds
        self._directories: Callable[[], list[str]] = list
        self._libc: Any = None
        self._fd = -1
        self._watched: dict[str, int] = {}
        self._timer: Timer | None = None
        self._active = False

    def start(self, directories: Callable[[], list[str]]) -> None:
        """Begin to watch. ``directories`` is asked again after every change."""
        self._directories = directories
        self._active = True
        self._reactor.acquire()
        self._reactor.call(self._begin)

    def stop(self) -> None:
        """Stop watching. Does not wait, so any thread may call it."""
        if self._active:
            self._active = False
            self._reactor.call(self._end)
            self._reactor.release()

    def refresh(self) -> None:
        """``directories`` returns something else now."""
        self._reactor.call(self._look_again)

    # -- on the reactor thread -------------------------------------------

    def _look_again(self) -> None:
        if self._fd >= 0:
            self._add_directories()
            self._callback()

    def _begin(self) -> None:
        if not self._active:
            return
        self._fd = self._open()
        if self._fd >= 0 and self._add_directories():
            self._reactor.watch(self._fd, selectors.EVENT_READ, self._on_event)
            self._callback()
        else:
            _log.debug("polling for changes every %s seconds", POLL_SECONDS)
            self._close()
            self._timer = self._reactor.later(POLL_SECONDS, self._poll)

    def _end(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        self._close()

    def _open(self) -> int:
        if not sys.platform.startswith(("linux", "android")):
            return -1
        try:
            import ctypes

            self._libc = ctypes.CDLL(None)
            return int(self._libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC))
        except (ImportError, OSError, AttributeError):
            return -1

    def _close(self) -> None:
        if self._fd >= 0:
            self._reactor.unwatch(self._fd)
            os.close(self._fd)
            self._fd = -1
            self._watched.clear()

    def _add_directories(self) -> bool:
        """Returns False if one of them cannot be watched."""
        wanted = self._directories()
        for path in self._watched.keys() - set(wanted):
            self._libc.inotify_rm_watch(self._fd, self._watched.pop(path))
        works = True
        for path in wanted:
            # Adding a directory again has no effect, unless it is a new one.
            watch = self._libc.inotify_add_watch(self._fd, os.fsencode(path), _EVENTS)
            if watch >= 0:
                self._watched[path] = watch
            else:
                works = False
        return works

    def _on_event(self, _events: int) -> None:
        try:
            while os.read(self._fd, 64 * 1024):
                pass
        except BlockingIOError:
            pass
        if self._timer is not None:
            self._timer.cancel()
        self._timer = self._reactor.later(self._settle_seconds, self._settled)

    def _settled(self) -> None:
        self._timer = None
        self._add_directories()
        self._callback()

    def _poll(self) -> None:
        self._timer = self._reactor.later(POLL_SECONDS, self._poll)
        self._callback()
