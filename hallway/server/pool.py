"""The threads that run request handlers.

There are two lanes. *Heavy* work, meaning tool calls, may occupy only part of
the pool, so a few slow tools can never keep a client from listing tools or
reading a small file. Threads start on demand and exit when they have been idle
for a while: an idle server on a phone should cost as little as possible.

``concurrent.futures`` offers neither lanes nor shrinking, and importing it
costs about 25 ms and 4 MB on a phone.
"""

from __future__ import annotations

import collections
import threading
import time

from .. import log

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable

    Task = Callable[[], object]

_log = log.get("pool")


class WorkerPool:
    def __init__(
        self,
        *,
        light: int = 2,
        heavy: int = 2,
        max_queue: int = 64,
        idle_seconds: float = 15.0,
        name: str = "hallway-worker",
    ) -> None:
        if light < 1 or heavy < 1 or max_queue < 1:
            raise ValueError("light, heavy and max_queue must be at least 1")
        self._light_limit = light
        self._heavy_limit = heavy
        self._max_queue = max_queue
        self._idle_seconds = idle_seconds
        self._name = name
        self._cond = threading.Condition()
        self._light: collections.deque[Task] = collections.deque()
        self._heavy: collections.deque[Task] = collections.deque()
        self._threads: set[threading.Thread] = set()
        self._idle = 0
        self._heavy_running = 0
        self._running = 0
        self._closed = True
        self._counter = 0

    # -- control ---------------------------------------------------------

    def open(self) -> None:
        with self._cond:
            self._closed = False

    def close(self, timeout: float = 1.0) -> bool:
        """Stop accepting work, drop queued tasks and wait for running ones.

        Returns False if a task was still running after ``timeout`` seconds.
        Pool threads are daemons, so such a task cannot keep the process alive.
        """
        with self._cond:
            self._closed = True
            self._light.clear()
            self._heavy.clear()
            self._cond.notify_all()
            threads = [t for t in self._threads if t is not threading.current_thread()]
        deadline = time.monotonic() + timeout
        for thread in threads:
            thread.join(max(0.0, deadline - time.monotonic()))
        return not any(thread.is_alive() for thread in threads)

    def set_heavy_limit(self, limit: int) -> None:
        """Change how many heavy tasks may run at once, for example on low battery."""
        with self._cond:
            self._heavy_limit = max(1, limit)
            self._spawn_if_needed()
            self._cond.notify_all()

    # -- use -------------------------------------------------------------

    def submit(self, task: Task, *, heavy: bool = False) -> bool:
        """Queue a task.

        Returns False if the pool is closed, if the lane is full, or if the
        system has no thread left for it.
        """
        with self._cond:
            queue = self._heavy if heavy else self._light
            if self._closed or len(queue) >= self._max_queue:
                return False
            queue.append(task)
            self._spawn_if_needed()
            if not self._threads:
                queue.pop()
                return False
            self._cond.notify()
        return True

    @property
    def heavy_limit(self) -> int:
        return self._heavy_limit

    def stats(self) -> dict[str, int]:
        with self._cond:
            return {
                "threads": len(self._threads),
                "running": self._running,
                "heavy_running": self._heavy_running,
                "heavy_limit": self._heavy_limit,
                "queued": len(self._light) + len(self._heavy),
            }

    # -- internals (the condition's lock is held where noted) -------------

    def _runnable(self) -> int:
        """Queued tasks that could start right now. Lock held."""
        free_heavy = max(0, self._heavy_limit - self._heavy_running)
        return len(self._light) + min(len(self._heavy), free_heavy)

    def _spawn_if_needed(self) -> None:
        """Lock held."""
        limit = self._light_limit + self._heavy_limit
        while self._runnable() > self._idle and len(self._threads) < limit:
            self._counter += 1
            thread = threading.Thread(
                target=self._work, name=f"{self._name}-{self._counter}", daemon=True
            )
            self._threads.add(thread)
            self._idle += 1  # it counts as idle until it picks up a task
            try:
                thread.start()
            except RuntimeError:  # the system is out of threads or memory
                self._threads.discard(thread)
                self._idle -= 1
                _log.warning("cannot start another worker thread")
                return

    def _take(self) -> tuple[Task, bool] | None:
        """Lock held."""
        if self._light:
            return self._light.popleft(), False
        if self._heavy and self._heavy_running < self._heavy_limit:
            return self._heavy.popleft(), True
        return None

    def _work(self) -> None:
        cond = self._cond
        while True:
            with cond:
                picked = self._take()
                while picked is None:
                    if self._closed or not cond.wait(self._idle_seconds):
                        picked = None if self._closed else self._take()
                        if picked is None:
                            self._idle -= 1
                            self._threads.discard(threading.current_thread())
                            return
                        break
                    picked = self._take()
                task, heavy = picked
                self._idle -= 1
                self._running += 1
                self._heavy_running += heavy
            try:
                task()
            except Exception:
                _log.exception("a task failed")
            finally:
                # Do not keep the last task's arguments alive while idle.
                del task
                with cond:
                    self._idle += 1
                    self._running -= 1
                    self._heavy_running -= heavy
