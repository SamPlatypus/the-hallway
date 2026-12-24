"""The processes in which plugins run.

A process is started for the first call of a plugin and stays for a while, so
that the next call takes about a millisecond. Then it is ended, because every
process costs about 12 MB that the language model can use better.
"""

from __future__ import annotations

import os
import sys
import threading
import time

from .. import log
from ..device import facts
from ..errors import ToolError, Unavailable
from .process import GRACE_SECONDS, CannotStart, Failed, Process, environment

TYPE_CHECKING = False
if TYPE_CHECKING:
    from typing import Any

    from ..server.cancel import CancelToken
    from ..server.context import RequestContext
    from ..server.core import Server
    from ..transport.reactor import Timer
    from .inprocess import InProcess
    from .needs import Needs

    Runner = Process | InProcess

_log = log.get("sandbox")

#: What a process needs at the least.
_LEAST_MB = 32
#: How long a process stays without work while memory is short.
_FRUGAL_SECONDS = 5.0


class SandboxLimits:
    """Bounds for plugins. The defaults suit a phone."""

    __slots__ = (
        "call_seconds",
        "idle_seconds",
        "max_file_mb",
        "max_processes",
        "max_result_mb",
        "memory_mb",
        "start_seconds",
    )

    def __init__(
        self,
        *,
        call_seconds: float = 30.0,
        start_seconds: float = 20.0,
        idle_seconds: float = 60.0,
        max_processes: int = 3,
        memory_mb: int = 256,
        max_result_mb: float = 4.0,
        max_file_mb: int = 1024,
    ) -> None:
        #: How long a call may take, unless the tool has its own ``timeout``.
        self.call_seconds = call_seconds
        #: How long loading a plugin may take.
        self.start_seconds = start_seconds
        #: How long a process stays without work.
        self.idle_seconds = idle_seconds
        #: Android 12 and later end programs that have too many processes.
        self.max_processes = max(1, max_processes)
        #: Memory per process, unless the plugin asks for another amount.
        self.memory_mb = memory_mb
        self.max_result_mb = max_result_mb
        #: Largest file that a plugin may write.
        self.max_file_mb = max_file_mb


class Plugin:
    """One version of one plugin: what runs in a process."""

    def __init__(self, path: str, fingerprint: str, needs: Needs, data_dir: str) -> None:
        self.path = path
        self.fingerprint = fingerprint
        self.needs = needs
        self.data_dir = data_dir
        self.label = os.path.basename(path)

    def is_same(self, other: Plugin) -> bool:
        return self.path == other.path and self.fingerprint == other.fingerprint

    def check(self) -> None:
        """Raise :class:`Unavailable` if this version cannot be loaded any more."""

    def is_last_good(self) -> bool:
        """Whether the file has a mistake now, so that only this version works."""
        return False

    def resolved_needs(self) -> dict[str, Any]:
        """``NEEDS`` with the final paths."""
        return self.needs.to_dict()


class Sandbox:
    """Runs plugins in processes and keeps some of these ready.

    Several plugin folders can share one. ``isolate=False`` runs plugins inside
    the server instead, which also happens if other processes are impossible.
    """

    def __init__(self, limits: SandboxLimits | None = None, *, isolate: bool = True) -> None:
        self.limits = limits or SandboxLimits()
        self.isolate = isolate
        #: The cores of the processor on which new processes run, if not on all.
        self.cores: tuple[int, ...] = ()
        self._is_frugal = False
        self._server: Server | None = None
        self._cond = threading.Condition()
        self._runners: list[Runner] = []
        #: Those that are working, and the request they work for.
        self._busy: dict[Runner, CancelToken | None] = {}
        self._starting = 0
        self._stopped = False
        self._timer_lock = threading.Lock()
        self._uses_reactor = False
        self._timer: Timer | None = None

    # -- life cycle ------------------------------------------------------

    def start(self, server: Server | None) -> None:
        """Allow plugins to run. ``server`` lends its threads for tidying up."""
        self._server = server
        with self._cond:
            self._stopped = False

    def stop(self) -> None:
        """End all processes. Those that are busy are not waited for."""
        with self._cond:
            self._stopped = True
            idle = [runner for runner in self._runners if runner not in self._busy]
            for runner in self._busy:
                runner.kill()  # the thread that uses it cleans up
            self._runners = [runner for runner in self._runners if runner in self._busy]
            self._cond.notify_all()
        self._end(idle)

    def status(self) -> list[dict[str, Any]]:
        """The processes that are running."""
        now = time.monotonic()
        with self._cond:
            return [
                {
                    "plugin": runner.label,
                    "pid": runner.pid,
                    "busy": runner in self._busy,
                    "idle_seconds": 0.0
                    if runner in self._busy
                    else round(now - runner.idle_since, 1),
                }
                for runner in self._runners
            ]

    def set_frugal(self, frugal: bool) -> None:
        """Get by with a single process that does not wait long for work."""
        self._is_frugal = frugal
        server = self._server
        if frugal and server is not None:
            server.pool.submit(self.trim)
            server.reactor.call(self._schedule)  # the timer is set for later

    @property
    def max_processes(self) -> int:
        """How many there may be now."""
        return 1 if self._is_frugal else self.limits.max_processes

    def _patience(self) -> float:
        """How long a process may stay without work."""
        seconds = self.limits.idle_seconds
        return min(_FRUGAL_SECONDS, seconds) if self._is_frugal else seconds

    def trim(self, keep: int = 0) -> int:
        """End idle processes, for example because memory is short."""
        with self._cond:
            idle = self._idle()
            unwanted = idle[: max(0, len(idle) - keep)]
            self._forget(unwanted)
        self._end(unwanted)
        return len(unwanted)

    # -- for plugin folders ----------------------------------------------

    def load(self, plugin: Plugin) -> dict[str, Any]:
        """Run a plugin that is new or has changed, to learn what it offers.

        Returns ``items`` with what it defines, and facts about the process:
        ``rss`` (memory in kB), ``memory_limited`` and ``network_blocked``.
        """
        try:
            runner, ready = self._obtain(plugin, None)
        except Failed as exc:
            raise ValueError(str(exc)) from None
        self._give_back(runner)
        with self._cond:
            outdated = [
                other
                for other in self._idle()
                if other.plugin.path == plugin.path and not other.plugin.is_same(plugin)
            ]
            self._forget(outdated)
        self._end(outdated)
        return ready

    def call(
        self, plugin: Plugin, message: dict[str, Any], request: RequestContext
    ) -> dict[str, Any]:
        """Let a plugin do something and return the result."""
        try:
            runner, _ = self._obtain(plugin, request)
        except Failed as exc:
            raise ToolError(f"{plugin.label} cannot be started: {exc}") from None
        except Unavailable as exc:
            raise ToolError(f"{message['key']} is not possible right now: {exc}") from None
        try:
            return runner.call(message, request)
        finally:
            self._give_back(runner)

    # -- processes -------------------------------------------------------

    def _obtain(
        self, plugin: Plugin, request: RequestContext | None
    ) -> tuple[Runner, dict[str, Any]]:
        """Reserve a process for a plugin. Starts one if there is none.

        Without a request the plugin is to be loaded afresh and described.
        """
        patience = time.monotonic() + self.limits.start_seconds
        unwanted: list[Runner] = []
        found: Runner | None = None
        try:
            with self._cond:
                while True:
                    if self._stopped:
                        raise Unavailable("the server is stopping")
                    if request is not None:
                        request.cancel.raise_if_cancelled()
                        found = self._find(plugin, unwanted)
                        if found is not None:
                            self._busy[found] = request.cancel
                            return found, {}
                    if len(self._runners) + self._starting < self.max_processes:
                        break
                    idle = self._idle()
                    if idle:
                        unwanted.append(idle[0])
                        self._forget(idle[:1])
                        break
                    if request is None or self._waits_for(request):
                        break  # one more, for a moment
                    if time.monotonic() >= patience:
                        raise Unavailable("too many other plugins are busy")
                    self._cond.wait(0.5)
                self._starting += 1
        finally:
            self._end(unwanted)
        try:
            return self._start(plugin, request)
        finally:
            with self._cond:
                self._starting -= 1
                self._cond.notify_all()

    def _find(self, plugin: Plugin, unwanted: list[Runner]) -> Runner | None:
        """An idle process for the plugin. Lock held. Sorts out useless ones."""
        for runner in reversed(self._idle()):
            other: Plugin = runner.plugin
            if other.path != plugin.path:
                continue
            if other.is_same(plugin) and runner.usable:
                return runner
            # It has crashed meanwhile, or it runs another version.
            unwanted.append(runner)
            self._forget([runner])
        return None

    def _waits_for(self, request: RequestContext) -> bool:
        """Whether a process waits for what is to be done. Lock held.

        Plugins can use each other. If all of them waited for a process while
        they occupy one, it would never go on.
        """
        return any(cancel is request.cancel for cancel in self._busy.values())

    def _start(
        self, plugin: Plugin, request: RequestContext | None
    ) -> tuple[Runner, dict[str, Any]]:
        describe = request is None
        if not describe:
            plugin.check()
        self._make_room(plugin.needs)
        os.makedirs(plugin.data_dir, mode=0o700, exist_ok=True)
        limits = self.limits
        needs = plugin.needs
        max_result = int(limits.max_result_mb * 1e6)
        setup = {
            "path": plugin.path,
            "needs": plugin.resolved_needs(),
            "describe": describe,
            "data": plugin.data_dir,
            "import": _import_path(),
            "seconds": limits.start_seconds,
            "memory_mb": needs.memory_mb or limits.memory_mb,
            "max_result": max_result,
            "max_file": limits.max_file_mb << 20,
            "cores": self.cores,
        }
        variables = environment(needs.env, network=bool(needs.network), directory=plugin.data_dir)
        started = time.monotonic()
        attempts = 0
        while True:
            runner = self._new_runner(plugin.label, max_result)
            attempts += 1
            try:
                ready = runner.start(setup, variables, plugin.data_dir)
                break
            except CannotStart as exc:
                if exc.lasting:
                    self.isolate = False
                    _log.warning(
                        "plugins run inside the server, which cannot protect itself from them, "
                        "because this system does not allow other processes (%s)",
                        exc,
                    )
                elif attempts > 1 or not self.trim():
                    # Without the idle ones there is as much memory as can be.
                    raise Unavailable(f"no process can be started ({exc})") from None
        _log.debug("%s runs after %.0f ms", plugin.label, (time.monotonic() - started) * 1000)
        runner.plugin = plugin
        with self._cond:
            if self._stopped:
                runner.kill()
            self._runners.append(runner)
            self._busy[runner] = None if request is None else request.cancel
        self._look_after()
        return runner, ready

    def _make_room(self, needs: Needs) -> None:
        """Do without a plugin rather than have Android end the language model.

        What a plugin asks for is only the most that it may take. So half of it
        has to do.
        """
        if not self.isolate:
            return
        wanted = max(_LEAST_MB, (needs.memory_mb or 0) // 2) << 20
        available = facts.memory().get("available", wanted)
        if available < wanted and self.trim():
            available = facts.memory().get("available", wanted)
        if available < wanted:
            most = f"may need {needs.memory_mb} MB of memory" if needs.memory_mb else "needs memory"
            raise Unavailable(f"it {most}, and only {available >> 20} MB are left on the phone")

    def _new_runner(self, label: str, max_result: int) -> Runner:
        if self.isolate:
            return Process(label, max_message=max_result + 1024)
        from .inprocess import InProcess

        return InProcess(label)

    def _give_back(self, runner: Runner) -> None:
        runner.idle_since = time.monotonic()
        with self._cond:
            self._busy.pop(runner, None)
            unwanted = [runner] if runner.spent or self._stopped else []
            if not unwanted and len(self._runners) > self.max_processes:
                unwanted = self._idle()[:1]  # there was one more for a moment
            self._forget(unwanted)
            self._cond.notify_all()
        self._end(unwanted)

    def _idle(self) -> list[Runner]:
        """Those without work, the most recently used one last. Lock held."""
        idle = [runner for runner in self._runners if runner not in self._busy]
        return sorted(idle, key=lambda runner: runner.idle_since)

    def _forget(self, runners: list[Runner]) -> None:
        """Lock held. :meth:`_end` must follow, without the lock."""
        for runner in runners:
            if runner in self._runners:
                self._runners.remove(runner)

    def _end(self, runners: list[Runner]) -> None:
        if runners:
            for runner in runners:
                if not runner.spent:
                    runner.dismiss()  # so that all of them clean up at the same time
            for runner in runners:
                runner.close(GRACE_SECONDS)
            self._look_after()

    # -- ending processes that nobody needs ------------------------------

    def _look_after(self) -> None:
        """Have the server's I/O thread run a timer while there are processes."""
        server = self._server
        if server is None:
            return
        with self._timer_lock:
            wanted = bool(self._runners)
            if wanted and not self._uses_reactor:
                self._uses_reactor = True
                server.reactor.acquire()
                server.reactor.call(self._schedule)
            elif not wanted and self._uses_reactor:
                self._uses_reactor = False
                server.reactor.release()

    def _schedule(self) -> None:
        """Come back when the next process may end. On the I/O thread."""
        server = self._server
        timer, self._timer = self._timer, None
        if timer is not None:
            timer.cancel()
        if server is None or not self._uses_reactor:
            return
        patience = self._patience()
        with self._cond:
            idle = self._idle()
        pause = idle[0].idle_since + patience - time.monotonic() if idle else patience
        # What is overdue has a reason to stay, so there is no hurry.
        self._timer = server.reactor.later(pause if pause > 0 else patience, self._tidy)

    def _tidy(self) -> None:
        self._timer = None
        server = self._server
        # Ending a process may take a moment, and all sockets would have to wait.
        if server is None or not server.pool.submit(self._end_idle):
            self._schedule()

    def _end_idle(self) -> None:
        now = time.monotonic()
        patience = self._patience()
        with self._cond:
            overdue = [r for r in self._idle() if now - r.idle_since >= patience]
        # Looks into the registry, which has a lock of its own.
        unwanted = [runner for runner in overdue if not runner.plugin.is_last_good()]
        with self._cond:
            unwanted = [r for r in unwanted if r in self._runners and r not in self._busy]
            self._forget(unwanted)
        self._end(unwanted)
        if self._uses_reactor and self._server is not None:
            self._server.reactor.call(self._schedule)


def _import_path() -> list[str]:
    """Where the server finds installed packages.

    Not its own directory or the current one, where any file could be mistaken
    for a module.
    """
    roots = tuple({os.path.join(root, "") for root in (sys.prefix, sys.base_prefix)})
    return [
        entry
        for entry in sys.path
        if entry.startswith(roots) or entry.endswith(("site-packages", "dist-packages"))
    ]
