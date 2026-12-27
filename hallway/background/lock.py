"""Makes sure that a home has only one server in the background.

The kernel releases the lock when the process ends, however that happens. A file
that merely says "I am running" would stay behind when Android kills the server.
"""

from __future__ import annotations

import fcntl
import os
import time

#: Tells the program that replaces this one that it has the lock already.
_VARIABLE = "HALLWAY_LOCK_FD"
_ATTEMPTS = 10
_PAUSE = 0.02
#: How long to try again while others keep asking who has the lock.
_PATIENCE_SECONDS = 5.0


class Lock:
    """The lock, seen from the server."""

    def __init__(self, path: str) -> None:
        self.path = path
        self._fd: int | None = None

    def acquire(self) -> bool:
        """Take the lock. False if another process has it."""
        fd = self._inherited()
        if fd is None:
            fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
            if not _take(fd):
                os.close(fd)
                return False
        os.set_inheritable(fd, False)
        # In this order, it also works on a full disk if the file has some space.
        text = b"%d\n" % os.getpid()
        os.pwrite(fd, text, 0)
        os.ftruncate(fd, len(text))
        self._fd = fd
        return True

    def is_there(self) -> bool:
        """Whether the file is still where others look for it."""
        return self._fd is not None and _is_same(self._fd, self.path)

    def release(self) -> None:
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None

    def hand_over(self, environment: dict[str, str]) -> None:
        """Let the program that replaces this one keep the lock."""
        assert self._fd is not None
        os.set_inheritable(self._fd, True)
        environment[_VARIABLE] = str(self._fd)

    def _inherited(self) -> int | None:
        text = os.environ.pop(_VARIABLE, "")
        return int(text) if text.isdigit() and _is_same(int(text), self.path) else None


def _is_same(fd: int, path: str) -> bool:
    try:
        return os.path.samestat(os.fstat(fd), os.stat(path))
    except OSError:
        return False


def _take(fd: int) -> bool:
    """Whoever has the lock has it alone. Those who only ask can hold it together."""
    deadline = time.monotonic() + _PATIENCE_SECONDS
    while time.monotonic() < deadline:
        for kind in (fcntl.LOCK_EX, fcntl.LOCK_SH):
            try:
                fcntl.flock(fd, kind | fcntl.LOCK_NB)
            except BlockingIOError:
                continue
            if kind == fcntl.LOCK_EX:
                return True
            fcntl.flock(fd, fcntl.LOCK_UN)
            break  # somebody is asking, which takes only a moment
        else:
            return False
        time.sleep(_PAUSE / 10)
    return False


def holder(path: str) -> int | None:
    """The process that has the lock, or None."""
    for _ in range(_ATTEMPTS):
        try:
            fd = os.open(path, os.O_RDONLY)
        except FileNotFoundError:
            return None
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            return None
        except BlockingIOError:
            text = os.pread(fd, 32, 0).strip()
        finally:
            os.close(fd)
        if text.isdigit():
            return int(text)
        time.sleep(_PAUSE)  # it has just been taken
    return None
