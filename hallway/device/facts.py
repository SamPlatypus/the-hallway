"""Battery, memory, storage and the system, from wherever they can be read.

Android has closed many files that Linux programs usually read, and every
version a few more. So every function says what it knows, and leaves out what it
does not. All values are plain numbers and texts.
"""

from __future__ import annotations

import os
import sys
import threading
import time

from ..errors import ToolError
from . import termux
from .paths import is_android, places

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable
    from typing import Any

#: Asking Termux:API costs energy, so an answer is used for some time.
BATTERY_SECONDS = 60.0
_POWER_SUPPLY = "/sys/class/power_supply"

_lock = threading.Lock()
_kept: dict[str, tuple[float, Any]] = {}


def clock() -> float:
    """Seconds that also pass while the phone sleeps, unlike ``time.monotonic``."""
    which = getattr(time, "CLOCK_BOOTTIME", None)
    return time.monotonic() if which is None else time.clock_gettime(which)


def battery(max_age: float = BATTERY_SECONDS) -> dict[str, Any]:
    """``percent``, ``charging``, ``status``, ``plugged``, ``temperature``, ``health``.

    Empty if the phone does not tell, or if this is not a phone.
    """
    found: dict[str, Any] = _keep("battery", max_age, _read_battery)
    return found


def known_battery() -> tuple[dict[str, Any], float]:
    """What :func:`battery` returned the last time, and how many seconds ago.

    For those who cannot wait.
    """
    with _lock:
        when, found = _kept.get("battery", (-float("inf"), {}))
    return found, clock() - when


def memory() -> dict[str, int]:
    """``total`` and ``available`` memory in bytes."""
    names = {"MemTotal": "total", "MemAvailable": "available", "SwapFree": "swap_free"}
    found = {}
    for line in (_read("/proc/meminfo") or "").splitlines():
        name, _, value = line.partition(":")
        if name in names:
            found[names[name]] = int(value.split()[0]) * 1024
    return found


def storage() -> dict[str, dict[str, int]]:
    """``total`` and ``free`` bytes, of the app's own storage and others.

    On Android these are the ``shared`` storage, and a memory ``card``.
    """
    paths = {"own": os.path.expanduser("~")}
    if is_android():
        paths.update((name, path) for name, path in places().items() if name in ("shared", "card"))
    found = {}
    for name, path in paths.items():
        try:
            status = os.statvfs(path)
        except OSError:
            continue
        found[name] = {
            "total": status.f_blocks * status.f_frsize,
            "free": status.f_bavail * status.f_frsize,
        }
    return found


def system() -> dict[str, Any]:
    """The model of the phone, its system and how long it has been running."""
    facts: dict[str, Any] = _keep("system", 3600, _read_system)
    if hasattr(time, "CLOCK_BOOTTIME"):
        facts = {**facts, "running_seconds": round(clock())}
    return facts


def _read_battery() -> dict[str, Any]:
    # Reading a file costs nothing, compared with starting a program.
    return _battery_of_kernel() or _battery_of_termux()


def _battery_of_termux() -> dict[str, Any]:
    if not termux.is_available():
        return {}
    try:
        answer = termux.ask("termux-battery-status")
    except ToolError:
        return {}
    if not isinstance(answer, dict) or "percentage" not in answer:
        return {}
    status = str(answer.get("status", "")).lower()
    facts = {
        "percent": answer["percentage"],
        "charging": status in ("charging", "full"),
        "status": status.replace("_", " "),
        "plugged": str(answer.get("plugged", "")).upper() not in ("", "UNPLUGGED"),
        "temperature": answer.get("temperature"),
        "health": str(answer.get("health", "")).lower().replace("_", " ") or None,
    }
    return {name: value for name, value in facts.items() if value is not None}


def _battery_of_kernel() -> dict[str, Any]:
    """The battery as the kernel sees it. Android usually keeps it to itself."""
    for name in ("battery", "BAT0", "BAT1"):
        folder = f"{_POWER_SUPPLY}/{name}"
        percent = _read(f"{folder}/capacity")
        if percent is None or not percent.isdigit():
            continue
        status = (_read(f"{folder}/status") or "unknown").lower()
        facts: dict[str, Any] = {
            "percent": int(percent),
            "charging": status in ("charging", "full"),
            "status": status,
            "plugged": status in ("charging", "full", "not charging"),
        }
        health = _read(f"{folder}/health")
        if health and health.lower() != "unknown":
            facts["health"] = health.lower()
        temperature = _read(f"{folder}/temp")
        if temperature and temperature.lstrip("-").isdigit():
            facts["temperature"] = int(temperature) / 10
        return facts
    return {}


def _read_system() -> dict[str, Any]:
    names = os.uname()
    facts: dict[str, Any] = {
        "system": "Android" if is_android() else names.sysname,
        "kernel": names.release,
        "processor": names.machine,
        "cores": os.cpu_count(),
        "python": sys.version.split()[0],
    }
    getprop = termux.program("getprop") if is_android() else None
    if getprop is not None:
        for name, key in (
            ("version", "ro.build.version.release"),
            ("maker", "ro.product.manufacturer"),
            ("model", "ro.product.model"),
        ):
            try:
                facts[name] = termux.call("getprop", key, seconds=3)
            except ToolError:
                break
    return {name: value for name, value in facts.items() if value}


def _keep(name: str, seconds: float, read: Callable[[], Any]) -> Any:
    """Read something, or return what was read a short time ago."""
    with _lock:
        known = _kept.get(name)
    if known is not None and clock() - known[0] < seconds:
        return known[1]
    value = read()
    with _lock:
        _kept[name] = clock(), value
    return value


def forget() -> None:
    """Read everything again next time."""
    with _lock:
        _kept.clear()


def _read(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8") as file:
            return file.read().strip()
    except (OSError, ValueError):
        return None
