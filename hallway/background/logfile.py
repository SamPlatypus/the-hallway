"""The log file of the server in the background. It never gets very large."""

from __future__ import annotations

import os
import threading
import time

#: When to start a new file. The one before is kept.
MAX_BYTES = 1_000_000

_OUT, _ERR = 1, 2


class LogFile:
    """Writes messages with their date. Use it with :func:`hallway.log.configure`.

    Standard output and error lead to the same file. So it also gets what
    Python or a library prints there by itself.
    """

    def __init__(self, path: str, *, max_bytes: int = MAX_BYTES) -> None:
        self.path = path
        self._max_bytes = max_bytes
        self._lock = threading.Lock()

    def __call__(self, level: str, component: str, message: str) -> None:
        date = time.strftime("%Y-%m-%d %H:%M:%S")
        text = f"{date} {level:<7} {component}: {message}\n"
        with self._lock:
            try:
                if os.fstat(_ERR).st_size > self._max_bytes:
                    self._begin_another()
                os.write(_ERR, text.encode("utf-8", "replace"))
            except OSError:
                pass  # the storage is full, which must not stop the server

    def _begin_another(self) -> None:
        os.replace(self.path, before(self.path))
        fd = open_log(self.path)
        try:
            os.dup2(fd, _OUT)
            os.dup2(fd, _ERR)
        finally:
            os.close(fd)


def before(path: str) -> str:
    """Where the log file before this one is."""
    return f"{path}.1"


def open_log(path: str) -> int:
    """Open a log file to add something. Nobody else may read it."""
    return os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)


def is_standard_error(path: str) -> bool:
    """Whether standard error leads to this file."""
    try:
        ours, theirs = os.fstat(_ERR), os.stat(path)
    except OSError:
        return False
    return (ours.st_dev, ours.st_ino) == (theirs.st_dev, theirs.st_ino)


def last_lines(path: str, count: int, *, after: int = 0) -> list[str]:
    """The end of a log file, but nothing before the position ``after``."""
    from collections import deque

    lines: deque[str] = deque(maxlen=count)
    for name in (path,) if after else (before(path), path):
        try:
            with open(name, encoding="utf-8", errors="replace") as file:
                if after and os.fstat(file.fileno()).st_size >= after:
                    file.seek(after)
                lines.extend(line.rstrip("\n") for line in file)
        except FileNotFoundError:
            pass
    return list(lines)
