"""The threads that run request handlers.

There are three lanes. *Heavy* work, meaning tool calls, may occupy only part of
the pool, so a few slow tools can never keep a client from listing tools or
reading a small file. What happens in the *background*, meaning the handlers of
events, has threads of its own as well, because nobody is waiting for it, but
somebody may be waiting for a tool. Threads start on demand and exit when they
have been idle for a while: an idle server on a phone should cost as little as
possible.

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

#: In the order in which they get a free thread.
LIGHT, HEAVY, BACKGROUND = "light", "heavy", "background"


class _Lane:
    __slots__ = ("limit", "running", "tasks")

    def __init__(self) -> None:
        self.tasks: collections.deque[Task] = collections.deque()
        self.running = 0
        #: How many of its tasks may run at once.
        self.limit = 1

    def ready(self) -> int:
        """How many of the waiting tasks could start right now."""
        return max(0, min(len(self.tasks), self.limit - self.running))


class WorkerPool:
    def __init__(
        self,
        *,
        light: int = 2,
        heavy: int = 2,
        background: int = 1,
        max_queue: int = 64,
        idle_seconds: float = 15.0,
        name: str = "hallway-worker",
    ) -> None:
        if min(light, heavy, background, max_queue) < 1:
            raise ValueError("light, heavy, background and max_queue must be at least 1")
        self._light = light
        self._background = background
        self._max_queue = max_queue
        self._idle_seconds = idle_seconds
        self._name = name
        self._cond = threading.Condition()
        self._lanes = {name: _Lane() for name in (LIGHT, HEAVY, BACKGROUND)}
        self._set_limits(heavy)
        self._threads: set[threading.Thread] = set()
        self._idle = 0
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
            for lane in self._lanes.values():
                lane.tasks.clear()
            self._cond.notify_all()
            threads = [t for t in self._threads if t is not threading.current_thread()]
        deadline = time.monotonic() + timeout
        for thread in threads:
            thread.join(max(0.0, deadline - time.monotonic()))
        return not any(thread.is_alive() for thread in threads)

    def set_heavy_limit(self, limit: int) -> None:
        """Change how many heavy tasks may run at once, for example on low battery.

        There are never more in the background, either.
        """
        with self._cond:
            self._set_limits(max(1, limit))
            self._spawn_if_needed()
            self._cond.notify_all()

    # -- use -------------------------------------------------------------

    def submit(self, task: Task, *, lane: str = LIGHT) -> bool:
        """Queue a task.

        Returns False if the pool is closed, if the lane is full, or if the
        system has no thread left for it.
        """
        with self._cond:
            queue = self._lanes[lane].tasks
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
        return self._lanes[HEAVY].limit

    def stats(self) -> dict[str, int]:
        with self._cond:
            lanes = self._lanes.values()
            return {
                "threads": len(self._threads),
                "running": sum(lane.running for lane in lanes),
                "heavy_running": self._lanes[HEAVY].running,
                "heavy_limit": self._lanes[HEAVY].limit,
                "queued": sum(len(lane.tasks) for lane in lanes),
            }

    # -- internals (the condition's lock is held where noted) -------------

    def _set_limits(self, heavy: int) -> None:
        """Lock held."""
        # Light work may use the threads for tools as well, while they are free.
        self._lanes[LIGHT].limit = self._light + heavy
        self._lanes[HEAVY].limit = heavy
        self._lanes[BACKGROUND].limit = min(heavy, self._background)

    def _spawn_if_needed(self) -> None:
        """Lock held."""
        ready = sum(lane.ready() for lane in self._lanes.values())
        most = self._lanes[LIGHT].limit + self._lanes[BACKGROUND].limit
        while ready > self._idle and len(self._threads) < most:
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

    def _take(self) -> tuple[Task, _Lane] | None:
        """Lock held."""
        for lane in self._lanes.values():
            if lane.ready():
                return lane.tasks.popleft(), lane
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
                task, lane = picked
                self._idle -= 1
                lane.running += 1
            try:
                task()
            except Exception:
                _log.exception("a task failed")
            finally:
                # Do not keep the last task's arguments alive while idle.
                del task
                with cond:
                    self._idle += 1
                    lane.running -= 1
