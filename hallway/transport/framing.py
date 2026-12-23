"""Newline-delimited JSON, the framing used by stdio and Unix sockets."""

from __future__ import annotations

import collections
import threading

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable, Hashable, Iterator


class LineTooLong(Exception):
    """A line exceeded the limit. The rest of that line has been skipped."""


class LineSplitter:
    """Cuts a byte stream into lines.

    A line longer than ``limit`` is discarded up to its end instead of being
    buffered, so a faulty client cannot exhaust the phone's memory, and the
    messages after it are still understood.
    """

    __slots__ = ("_buffer", "_limit", "_skipping")

    def __init__(self, limit: int) -> None:
        self._limit = limit
        self._buffer = bytearray()
        self._skipping = False

    def feed(self, data: bytes) -> Iterator[bytes | None]:
        """Yield each complete line, or ``None`` where a line was too long."""
        start = 0
        while True:
            end = data.find(b"\n", start)
            if end < 0:
                break
            piece = data[start:end]
            start = end + 1
            if self._skipping:
                self._skipping = False
                self._buffer.clear()
                yield None
                continue
            if self._buffer:
                self._buffer += piece
                line = bytes(self._buffer)
                self._buffer.clear()
            else:
                line = piece
            if len(line) > self._limit:
                yield None
            else:
                line = line.strip()
                if line:
                    yield line
        rest = data[start:] if start else data
        if not self._skipping and rest:
            self._buffer += rest
            if len(self._buffer) > self._limit:
                self._skipping = True
                self._buffer.clear()

    def finish(self) -> bytes | None:
        """The last line, if the stream ended without a newline."""
        line = bytes(self._buffer).strip()
        self._buffer.clear()
        return line if line and not self._skipping else None


class _Item:
    __slots__ = ("droppable", "key", "payload")

    def __init__(self, payload: bytes, key: Hashable | None, droppable: bool) -> None:
        self.payload = payload
        self.key = key
        self.droppable = droppable


class Outbox:
    """Messages waiting to be written to one client.

    Handlers must never block on a client that reads slowly, so they only queue
    here. Three classes of messages keep the queue bounded:

    * responses are always kept;
    * messages with a ``key`` replace an unsent message with the same key, so a
      hundred "the tool list changed" events become one;
    * ``droppable`` messages (progress, log lines) are discarded while more than
      ``max_droppable`` of them are waiting.
    """

    __slots__ = ("_bytes", "_closed", "_cond", "_droppable", "_items", "_keys", "_wake", "limit")

    def __init__(
        self, *, max_droppable: int = 128, wake: Callable[[], object] | None = None
    ) -> None:
        self.limit = max_droppable
        self._wake = wake
        self._cond = threading.Condition()
        self._items: collections.deque[_Item] = collections.deque()
        self._keys: dict[Hashable, _Item] = {}
        self._droppable = 0
        self._bytes = 0
        self._closed = False

    def put(self, payload: bytes, *, key: Hashable | None = None, droppable: bool = False) -> bool:
        """Queue a message. False if it was dropped or the client is gone."""
        with self._cond:
            if self._closed:
                return False
            if key is not None:
                waiting = self._keys.get(key)
                if waiting is not None:
                    self._bytes += len(payload) - len(waiting.payload)
                    waiting.payload = payload
                    return True
            if droppable:
                if self._droppable >= self.limit:
                    return False
                self._droppable += 1
            item = _Item(payload, key, droppable)
            self._items.append(item)
            self._bytes += len(payload)
            if key is not None:
                self._keys[key] = item
            self._cond.notify_all()
        if self._wake is not None:
            self._wake()
        return True

    def take(self, timeout: float | None = 0) -> list[bytes] | None:
        """Remove and return everything queued.

        Waits up to ``timeout`` seconds (``None``: forever) for a first message.
        Returns ``None`` once the outbox is closed and empty.
        """
        with self._cond:
            if not self._items and not self._closed and timeout != 0:
                self._cond.wait_for(lambda: self._items or self._closed, timeout)
            if not self._items:
                return None if self._closed else []
            payloads = [item.payload for item in self._items]
            self._items.clear()
            self._keys.clear()
            self._droppable = 0
            self._bytes = 0
            self._cond.notify_all()
            return payloads

    @property
    def pending_bytes(self) -> int:
        return self._bytes

    @property
    def closed(self) -> bool:
        return self._closed

    def wait_until_below(self, limit: int, timeout: float | None = None) -> bool:
        """Block while more than ``limit`` bytes are waiting."""
        with self._cond:
            return self._cond.wait_for(lambda: self._bytes <= limit or self._closed, timeout)

    def close(self) -> None:
        """Accept nothing more. What is queued can still be taken."""
        with self._cond:
            self._closed = True
            self._cond.notify_all()
        if self._wake is not None:
            self._wake()
