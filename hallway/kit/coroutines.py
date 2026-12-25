"""Running the ``async`` functions of an application and of its connectors.

All of them share one event loop, because a connection that one of them has
opened belongs to its loop. If the application has a loop, it is that one: see
:mod:`hallway.aio`. Otherwise there is one in a thread of its own, from the
first time that it is needed. Importing ``asyncio`` takes a phone 50 ms and
10 MB, so a server without such functions does not do it.

This is not about plugins. They have processes and loops of their own.
"""

from __future__ import annotations

import sys
import threading
import time

from .. import log
from ..errors import RequestCancelled

TYPE_CHECKING = False
if TYPE_CHECKING:
    from asyncio import AbstractEventLoop, Task
    from collections.abc import Awaitable, Callable
    from typing import Any

    from ..server.cancel import CancelToken

    Outcome = tuple[Any, BaseException | None]

_log = log.get("app")

#: How long the last functions may take to tidy up when the server stops.
_CLOSE_SECONDS = 2.0


def must_not_wait() -> bool:
    """Whether this thread runs an event loop, and with it perhaps a whole application."""
    asyncio = sys.modules.get("asyncio")
    if asyncio is None:
        return False
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


class Running:
    """Something that runs in the loop while another thread waits for it."""

    __slots__ = ("_is_cancelled", "_loop", "_on_end", "_over", "_task", "interrupted")

    def __init__(
        self,
        loop: AbstractEventLoop,
        value: Awaitable[Any],
        on_end: Callable[[Running], object],
    ) -> None:
        self._loop = loop
        self._task: Task[Outcome] | None = None
        self._on_end = on_end
        self._over = threading.Event()
        self._is_cancelled = False
        self.interrupted = False
        loop.call_soon_threadsafe(self._start, value)

    def _start(self, value: Awaitable[Any]) -> None:
        self._task = self._loop.create_task(_outcome(value))
        self._task.add_done_callback(lambda _: self._finish(value))

    def _finish(self, value: Awaitable[Any]) -> None:
        dispose(value)
        self._over.set()
        self._on_end(self)

    def interrupt(self) -> None:
        """Nobody needs the result. It still gets the chance to tidy up."""
        self.interrupted = True
        try:
            self._loop.call_soon_threadsafe(self._cancel)
        except RuntimeError:  # the loop has been closed
            self._over.set()

    def _cancel(self) -> None:
        # Not more than once, because that would interrupt the tidying up as well.
        # There is a task, because this always comes after _start.
        if self._task is not None and not self._is_cancelled:
            self._is_cancelled = True
            self._task.cancel()

    def wait(self, seconds: float | None = None) -> bool:
        """Whether it has ended in this time."""
        return self._over.wait(seconds)

    def result(self) -> Any:
        """Wait until it has ended."""
        self.wait()
        task = self._task
        if task is None or not task.done() or task.cancelled():
            if self.interrupted:
                raise RequestCancelled("nobody waits for it any more")
            raise RuntimeError("the task was cancelled")
        value, error = task.result()
        if error is not None:
            raise error
        return value


async def _outcome(value: Awaitable[Any]) -> Outcome:
    """What it returns, and what it raises. Some exceptions would end the whole loop."""
    from asyncio import CancelledError

    try:
        return await value, None
    except CancelledError:
        raise
    except BaseException as exc:
        return None, exc


def dispose(value: Awaitable[Any]) -> None:
    """Python complains about a coroutine that was interrupted before it began."""
    import asyncio

    if asyncio.iscoroutine(value):
        value.close()


class Coroutines:
    """The event loop of a server."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._running: set[Running] = set()
        self._loop: AbstractEventLoop | None = None
        #: Runs our own loop.
        self._thread: threading.Thread | None = None

    def use(self, loop: AbstractEventLoop | None) -> None:
        """Run everything in the loop of the application until it is closed."""
        if loop is not None:
            self.close()
            with self._lock:
                self._loop = loop

    def require_another_thread(self, action: str) -> None:
        """Refuse to stop the loop for something that needs it."""
        if self._loop is None or not must_not_wait():
            return
        import asyncio

        if asyncio.get_running_loop() is self._loop:
            raise RuntimeError(
                f"this would stop the event loop that is needed to {action}. Leave the async with "
                f"statement, or write: await asyncio.to_thread(app.{action})"
            )

    def start(self, value: Awaitable[Any]) -> Running:
        import asyncio

        with self._lock:
            if self._loop is None:
                self._loop = asyncio.new_event_loop()
                self._thread = threading.Thread(
                    target=_run, args=(self._loop,), name="hallway-async", daemon=True
                )
                self._thread.start()
            running = Running(self._loop, value, self._forget)
            self._running.add(running)
        return running

    def _forget(self, running: Running) -> None:
        with self._lock:
            self._running.discard(running)

    def finish(self, value: Any, cancel: CancelToken | None = None) -> Any:
        """What a function returned. If it was ``async``, wait in this thread for the end.

        ``cancel`` interrupts it.
        """
        if not hasattr(value, "__await__"):
            return value
        running = self.start(value)
        remove = None if cancel is None else cancel.on_cancel(running.interrupt)
        try:
            return running.result()
        finally:
            if remove is not None:
                remove()

    def close(self) -> None:
        """Interrupt what still runs, and end the loop if it is our own.

        If one is needed again, a new one begins.
        """
        with self._lock:
            thread, self._thread = self._thread, None
            loop, self._loop = self._loop, None
            rest = list(self._running)
            self._running.clear()
        for running in rest:
            running.interrupt()
        end = time.monotonic() + _CLOSE_SECONDS
        if not all(running.wait(max(0.0, end - time.monotonic())) for running in rest):
            _log.warning("an async function does not end although it was cancelled")
        if thread is not None and loop is not None:
            loop.call_soon_threadsafe(loop.stop)
            thread.join(_CLOSE_SECONDS)


def _run(loop: AbstractEventLoop) -> None:
    import asyncio

    asyncio.set_event_loop(loop)
    try:
        loop.run_forever()
    finally:
        tidy_up(loop)


def tidy_up(loop: AbstractEventLoop) -> None:
    """Interrupt what still runs in a loop that has stopped, and close it."""
    import asyncio

    try:
        tasks = asyncio.all_tasks(loop)
        for task in tasks:
            task.cancel()
        if tasks:
            loop.run_until_complete(asyncio.wait(tasks, timeout=_CLOSE_SECONDS))
        loop.run_until_complete(loop.shutdown_asyncgens())
    finally:
        loop.close()
