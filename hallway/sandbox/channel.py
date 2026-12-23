"""Messages between the server and a plugin's process.

One JSON document per line, over a pair of connected sockets. This is the side
inside the process; it needs nothing but ``os.read`` and ``os.write``.

The server sends::

    {"path": ..., "needs": {...}, "describe": true, ...}      to set it up, once
    {"action": "handle", "kind": "tool", "key": ..., "params": {...}, ...}    a call
    {"answer": {...}}  {"refused": "text"}  {"stop": true}    after "ask"

The process sends::

    {"ready": {...}}  {"failed": "text", "trace": "text"}     after the set-up
    {"progress": [done, total, message]}  {"log": [level, data]}  {"updated": uri}
    {"ask": {...}}
    {"done": {...}}  {"error": "text", "trace": "text"}  {"rpc": {...}}  {"suspended": true}
"""

from __future__ import annotations

import json
import os
import threading

TYPE_CHECKING = False
if TYPE_CHECKING:
    from typing import Any


class TooLarge(ValueError):
    """The message exceeds what the server accepts."""

    def __init__(self, size: int, limit: int) -> None:
        super().__init__(
            f"The result is too large: {_in_mb(size)} MB, and at most {_in_mb(limit)} MB are "
            "possible. Return less, or write it to a file."
        )


def _in_mb(size: int) -> str:
    return f"{size / 1e6:.1f}".removesuffix(".0")


class Channel:
    def __init__(self, fd: int) -> None:
        self._fd = fd
        self._buffer = b""
        # A tool may report progress from several threads.
        self._lock = threading.Lock()
        self.limit = 1 << 30

    def send(self, message: dict[str, Any]) -> None:
        data = json.dumps(message, separators=(",", ":"), allow_nan=False).encode("ascii") + b"\n"
        if len(data) > self.limit:
            raise TooLarge(len(data), self.limit)
        with self._lock:
            while data:
                data = data[os.write(self._fd, data) :]

    def receive(self) -> dict[str, Any] | None:
        """Wait for the next message. None if the server is gone."""
        pieces = [self._buffer]
        while b"\n" not in pieces[-1]:
            data = os.read(self._fd, 65536)
            if not data:
                return None
            pieces.append(data)
        line, _, self._buffer = b"".join(pieces).partition(b"\n")
        message = json.loads(line)
        return message if isinstance(message, dict) else {}
