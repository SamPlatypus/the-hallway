"""Goes easy on the phone when the battery or the memory is running out.

It has no timer, because waking up to look at the battery would drain it as
well. It looks when the server has something to do, and then at most once per
second. Asking Android about the battery can take a while, so no call waits for
the answer: it counts from the next one on.

The two are independent of each other:

*Saving energy* means one call at a time, and plugins that run on the slow cores
of the processor, which need less energy for the same work.

*Saving memory* means at most one process for plugins, which soon ends if it has
nothing to do.
"""

from __future__ import annotations

import threading
import time

from .. import log
from ..errors import ToolError
from . import facts
from .cores import economical_cores

TYPE_CHECKING = False
if TYPE_CHECKING:
    from typing import Any

    from ..sandbox.pool import Sandbox
    from ..server.core import Server

_log = log.get("power")

#: The least pause between two looks.
LOOK_SECONDS = 1.0
#: A battery does not change faster than this matters.
BATTERY_SECONDS = 300.0
#: How far it must be on the good side again, so that the state does not change
#: all the time: percentage points, and degrees.
_MARGIN = 3.0


class Governor:
    """The part of a server that watches battery and memory.

    ``saving_below`` is a charge of the battery in percent, and ``hot_above`` its
    temperature in °C. ``min_memory`` is the percentage of the memory that should
    stay available. What the phone does not tell has no effect.
    """

    name = "power"

    def __init__(
        self,
        sandbox: Sandbox | None = None,
        *,
        saving_below: float = 20,
        hot_above: float = 45,
        min_memory: float = 8,
    ) -> None:
        self.sandbox = sandbox
        self.saving_below = saving_below
        self.hot_above = hot_above
        self.min_memory = min_memory
        #: Why energy is saved, such as "the battery is at 12 %", or empty.
        self.saving = ""
        #: Why memory is saved, or empty.
        self.tight = ""
        self._server: Server | None = None
        self._lock = threading.Lock()
        self._next_look = 0.0
        self._is_asking = False
        #: Whether energy and memory are saved, as far as others have been told.
        self._told = (False, False)
        self._is_telling = False

    # -- as a part of a server --------------------------------------------

    def install(self, server: Server) -> None:
        self._server = server
        server.governor = self

    def capabilities(self, era: str) -> dict[str, Any]:
        return {}

    def start(self) -> None:
        self._next_look = 0.0
        self._is_asking = False

    def stop(self) -> None:
        pass

    def status(self) -> dict[str, Any]:
        """What is known now, without looking again."""
        battery, _ = facts.known_battery()
        return {
            "saving": self.saving or None,
            "tight": self.tight or None,
            "battery": battery,
            "memory": facts.memory(),
        }

    # -- looking ---------------------------------------------------------

    def look(self) -> None:
        """Called before every request. Takes no time worth mentioning."""
        now = time.monotonic()
        if now < self._next_look:
            return
        self._next_look = now + LOOK_SECONDS
        _, age = facts.known_battery()
        if age > BATTERY_SECONDS:
            self._ask()
        self._judge()

    def _ask(self) -> None:
        """Have another thread ask for the battery."""
        server = self._server
        with self._lock:
            if self._is_asking or server is None:
                return
            self._is_asking = True
        if not server.pool.submit(self._answer):
            self._is_asking = False

    def _answer(self) -> None:
        try:
            facts.battery(BATTERY_SECONDS)
        finally:
            self._is_asking = False
        self._judge()

    def _judge(self) -> None:
        memory = facts.memory()
        with self._lock:
            # The latest answer, which another thread may have got just now.
            battery, _ = facts.known_battery()
            before = bool(self.saving), bool(self.tight)
            self.saving = self._why_saving(battery, before[0])
            self.tight = self._why_tight(memory, before[1])
            if (bool(self.saving), bool(self.tight)) != before:
                self._adjust()
            if self._is_telling or not self._has_news():
                return
            self._is_telling = True
        self._tell()

    def _has_news(self) -> bool:
        return (bool(self.saving), bool(self.tight)) != self._told

    def _tell(self) -> None:
        """Tell others about the state. One thread at a time, so that the last one counts."""
        what = {(True, False): "energy", (False, True): "memory", (True, True): "energy and memory"}
        while True:
            with self._lock:
                if not self._has_news():
                    self._is_telling = False
                    return
                saving, tight = self.saving, self.tight
                self._told = now = bool(saving), bool(tight)
            if any(now):
                reasons = ", ".join(reason for reason in (saving, tight) if reason)
                _log.info("saving %s: %s", what[now], reasons)
            else:
                _log.info("there is enough of everything again")
            if self._server is not None:
                self._server.emit("power", {"saving": saving or None, "tight": tight or None})

    def _why_saving(self, battery: dict[str, Any], already: bool) -> str:
        margin = _MARGIN if already else 0
        percent, temperature = battery.get("percent"), battery.get("temperature")
        if temperature is not None and temperature > self.hot_above - margin:
            return f"the phone is hot ({temperature:.0f} °C)"
        if percent is None or battery.get("charging") or percent > self.saving_below + margin:
            return ""
        return f"the battery is at {percent:.0f} %"

    def _why_tight(self, memory: dict[str, int], already: bool) -> str:
        if not memory.get("total") or "available" not in memory:
            return ""
        percent = memory["available"] * 100 / memory["total"]
        if percent >= self.min_memory * (1.25 if already else 1):
            return ""
        return f"only {memory['available'] >> 20} MB of memory are available"

    # -- acting ----------------------------------------------------------

    def _adjust(self) -> None:
        server, sandbox = self._server, self.sandbox
        if server is not None:
            is_short = bool(self.saving or self.tight)
            server.pool.set_heavy_limit(1 if is_short else server.limits.heavy_threads)
        if sandbox is not None:
            sandbox.cores = economical_cores() if self.saving else ()
            sandbox.set_frugal(bool(self.tight))


def check_battery(needed: float, name: str) -> None:
    """Raise :class:`ToolError` if the battery is too low for something."""
    battery = facts.battery()
    percent = battery.get("percent")
    if percent is not None and percent < needed and not battery.get("charging"):
        raise ToolError(
            f"The battery is at {percent:.0f} %, and {name} needs at least {needed:.0f} %. "
            "Charge the phone first."
        )
