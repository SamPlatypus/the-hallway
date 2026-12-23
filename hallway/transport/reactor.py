"""One thread that watches many sockets.

HTTP clients and Unix socket clients share it. An open but silent connection
then costs neither a thread nor a wake-up, and a client that disappears is
noticed at once. ``asyncio`` would do the same job, but importing it takes
about 50 ms and 10 MB on a phone.

Everything except :meth:`Reactor.call` must run on the reactor thread.
"""

from __future__ import annotations

import collections
import heapq
import itertools
import selectors
import socket
import threading
import time

from .. import log

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable
    from typing import Any

    #: A socket, or the number of any file descriptor that can be polled.
    Pollable = socket.socket | int

_log = log.get("io")


class Timer:
    """Returned by :meth:`Reactor.later`; call :meth:`cancel` to disarm it."""

    __slots__ = ("_reactor", "callback")

    def __init__(self, reactor: Reactor, callback: Callable[[], object]) -> None:
        self._reactor = reactor
        self.callback: Callable[[], object] | None = callback

    def cancel(self) -> None:
        if self.callback is not None:
            self.callback = None
            self._reactor._timer_cancelled()


class Reactor:
    def __init__(self, name: str = "hallway-io") -> None:
        self._name = name
        self._lock = threading.Lock()
        self._users = 0
        self._thread: threading.Thread | None = None
        self._selector: selectors.BaseSelector | None = None
        self._wake: socket.socket | None = None
        self._waker: socket.socket | None = None
        self._signalled = False
        self._stopping = False
        self._calls: collections.deque[tuple[Callable[..., object], tuple[Any, ...]]] = (
            collections.deque()
        )
        self._timers: list[tuple[float, int, Timer]] = []
        self._cancelled_timers = 0
        self._order = itertools.count()

    # -- control, from any thread ----------------------------------------

    def acquire(self) -> None:
        """Start the thread, unless another user already did."""
        with self._lock:
            self._users += 1
            if self._users > 1:
                return
            if self._thread is not None:
                # The thread before could not be waited for, because it was the
                # one that called release(). Two must never run at once.
                self._thread.join()
            self._stopping = False
            self._signalled = False
            self._selector = selectors.DefaultSelector()
            self._wake, self._waker = socket.socketpair()
            self._wake.setblocking(False)
            self._waker.setblocking(False)
            self._selector.register(self._wake, selectors.EVENT_READ, self._on_wake)
            self._thread = threading.Thread(target=self._run, name=self._name, daemon=True)
            self._thread.start()

    def release(self, timeout: float = 2.0) -> None:
        """Stop the thread once nobody needs it any more."""
        with self._lock:
            self._users -= 1
            if self._users:
                return
            self.call(self._stop)
            if self._thread is not None and self._thread is not threading.current_thread():
                self._thread.join(timeout)

    def call(self, function: Callable[..., object], *args: Any) -> None:
        """Run ``function(*args)`` on the reactor thread soon."""
        self._calls.append((function, args))
        # If the flag is already set, the loop has not started to empty the
        # queue yet and will find this entry too.
        if not self._signalled:
            self._signalled = True
            waker = self._waker
            if waker is not None:
                try:
                    waker.send(b"\0")
                except OSError:
                    pass  # full (then a wake-up is on its way) or stopped

    def run_and_wait(self, function: Callable[[], object], timeout: float = 5.0) -> bool:
        """Run ``function`` on the reactor thread and wait until it is done."""
        if threading.current_thread() is self._thread:
            function()
            return True
        done = threading.Event()

        def wrapped() -> None:
            try:
                function()
            finally:
                done.set()

        self.call(wrapped)
        return done.wait(timeout)

    # -- for code on the reactor thread ----------------------------------

    def watch(self, sock: Pollable, events: int, callback: Callable[[int], object]) -> None:
        assert self._selector is not None
        self._selector.register(sock, events, callback)

    def rewatch(self, sock: Pollable, events: int, callback: Callable[[int], object]) -> None:
        assert self._selector is not None
        self._selector.modify(sock, events, callback)

    def unwatch(self, sock: Pollable) -> None:
        if self._selector is not None:
            try:
                self._selector.unregister(sock)
            except (KeyError, ValueError):
                pass

    def later(self, seconds: float, callback: Callable[[], object]) -> Timer:
        timer = Timer(self, callback)
        heapq.heappush(self._timers, (time.monotonic() + seconds, next(self._order), timer))
        return timer

    def _timer_cancelled(self) -> None:
        # A cancelled timer stays in the heap until its time comes. Busy
        # clients would fill the heap with them, so tidy up now and then.
        self._cancelled_timers += 1
        if self._cancelled_timers > 50 and self._cancelled_timers * 2 > len(self._timers):
            self._timers = [entry for entry in self._timers if entry[2].callback is not None]
            heapq.heapify(self._timers)
            self._cancelled_timers = 0

    # -- the loop --------------------------------------------------------

    def _on_wake(self, _events: int) -> None:
        assert self._wake is not None
        try:
            while self._wake.recv(4096):
                pass
        except BlockingIOError:
            pass

    def _stop(self) -> None:
        self._stopping = True

    def _guard(self, function: Callable[..., object], *args: Any) -> None:
        try:
            function(*args)
        except Exception:
            _log.exception("a handler failed")

    def _run(self) -> None:
        selector = self._selector
        assert selector is not None
        while not self._stopping:
            timeout = None
            while self._timers and self._timers[0][2].callback is None:
                heapq.heappop(self._timers)
            if self._timers:
                timeout = max(0.0, self._timers[0][0] - time.monotonic())
            if self._calls:
                timeout = 0
            try:
                ready = selector.select(timeout)
            except OSError:
                _log.exception("cannot wait for sockets")
                time.sleep(0.1)
                continue
            for key, events in ready:
                self._guard(key.data, events)
            # Clear the flag before emptying the queue: a call added from now
            # on either is found below or causes another wake-up.
            self._signalled = False
            for _ in range(len(self._calls)):
                function, args = self._calls.popleft()
                self._guard(function, *args)
            now = time.monotonic()
            while self._timers and self._timers[0][0] <= now:
                timer = heapq.heappop(self._timers)[2]
                callback, timer.callback = timer.callback, None
                if callback is not None:
                    self._guard(callback)
        while self._calls:
            function, args = self._calls.popleft()
            self._guard(function, *args)
        self._timers.clear()
        selector.close()
        for sock in (self._wake, self._waker):
            if sock is not None:
                sock.close()
        self._wake = self._waker = self._selector = None


class Acceptor:
    """Accepts the connections of a listening socket."""

    #: Pause after a failure. Without it, a process that has run out of file
    #: descriptors would try again thousands of times per second.
    RETRY_SECONDS = 1.0

    def __init__(
        self,
        reactor: Reactor,
        listener: socket.socket,
        on_connection: Callable[[socket.socket], object],
    ) -> None:
        self._reactor = reactor
        self._listener = listener
        self._on_connection = on_connection
        self._closed = False
        listener.setblocking(False)
        reactor.call(self._watch)

    def _watch(self) -> None:
        if not self._closed:
            self._reactor.watch(self._listener, selectors.EVENT_READ, self._accept)

    def _accept(self, _events: int) -> None:
        try:
            sock, _address = self._listener.accept()
        except (BlockingIOError, ConnectionError):
            return  # the client has already given up
        except OSError as exc:
            _log.warning("cannot accept a connection: %s", exc)
            self._reactor.unwatch(self._listener)
            self._reactor.later(self.RETRY_SECONDS, self._watch)
            return
        self._on_connection(sock)

    def close(self) -> None:
        """Stop accepting. May be called from any thread, and twice."""

        def close() -> None:
            if not self._closed:
                self._closed = True
                self._reactor.unwatch(self._listener)
                self._listener.close()

        self._reactor.run_and_wait(close)


def close_channels(
    reactor: Reactor, channels: Callable[[], list[Channel]], timeout: float = 1.0
) -> None:
    """Close channels after giving their unsent output a moment to leave."""
    deadline = time.monotonic() + timeout
    while any(channel.backlog for channel in channels()) and time.monotonic() < deadline:
        time.sleep(0.01)

    def close() -> None:
        for channel in channels():
            channel.close()

    reactor.run_and_wait(close)


class Channel:
    """A non-blocking stream socket with an output buffer."""

    #: Above this many unsent bytes, optional output should be held back.
    HIGH_WATER = 64 * 1024

    def __init__(
        self,
        reactor: Reactor,
        sock: socket.socket,
        *,
        on_data: Callable[[bytes], object],
        on_close: Callable[[], object],
        on_drain: Callable[[], object] | None = None,
    ) -> None:
        self._reactor = reactor
        self._sock = sock
        self._on_data = on_data
        self._on_close = on_close
        self._on_drain = on_drain
        self._out: collections.deque[memoryview] = collections.deque()
        self.backlog = 0
        self.closed = False
        self._closing = False
        self._reading = True
        self._discarding = False
        sock.setblocking(False)
        reactor.watch(sock, selectors.EVENT_READ, self._ready)
        self._events = selectors.EVENT_READ

    def write(self, data: bytes) -> None:
        if self.closed or self._closing or not data:
            return
        view = memoryview(data)
        if not self._out:
            try:
                view = view[self._sock.send(view) :]
            except BlockingIOError:
                pass
            except OSError:
                self.close()
                return
        if view:
            self._out.append(view)
            self.backlog += len(view)
            self._update()

    def pause(self) -> None:
        """Stop reading, so that the sender is slowed down."""
        self._reading = False
        self._update()

    def resume(self) -> None:
        self._reading = True
        self._update()

    def finish(self, linger: float = 2.0) -> None:
        """Send what is buffered, then close.

        Input that still arrives is read and thrown away for a moment. Closing
        a socket with unread input would make the kernel reset the connection,
        and the client might then lose the response.
        """
        if self.closed or self._closing:
            return
        self._closing = True
        self._discarding = True
        self._reading = True
        self._update()
        self._reactor.later(linger, self.close)
        if not self._out:
            self._half_close()

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        self._out.clear()
        self.backlog = 0
        self._reactor.unwatch(self._sock)
        try:
            self._sock.close()
        except OSError:
            pass
        self._on_close()

    def _half_close(self) -> None:
        try:
            self._sock.shutdown(socket.SHUT_WR)
        except OSError:
            self.close()

    def _update(self) -> None:
        if self.closed:
            return
        events = (selectors.EVENT_READ if self._reading else 0) | (
            selectors.EVENT_WRITE if self._out else 0
        )
        if events == self._events:
            return
        if not self._events:
            self._reactor.watch(self._sock, events, self._ready)
        elif not events:
            self._reactor.unwatch(self._sock)
        else:
            self._reactor.rewatch(self._sock, events, self._ready)
        self._events = events

    def _ready(self, events: int) -> None:
        if events & selectors.EVENT_WRITE:
            self._flush()
        if events & selectors.EVENT_READ and not self.closed:
            try:
                data = self._sock.recv(64 * 1024)
            except BlockingIOError:
                return
            except OSError:
                data = b""
            if not data:
                self.close()
            elif not self._discarding:
                self._on_data(data)

    def _flush(self) -> None:
        while self._out:
            view = self._out[0]
            try:
                sent = self._sock.send(view)
            except BlockingIOError:
                break
            except OSError:
                self.close()
                return
            self.backlog -= sent
            if sent < len(view):
                self._out[0] = view[sent:]
                break
            self._out.popleft()
        self._update()
        if not self._out and self._closing:
            self._half_close()
        elif self.backlog <= self.HIGH_WATER and self._on_drain is not None and not self._closing:
            self._on_drain()
