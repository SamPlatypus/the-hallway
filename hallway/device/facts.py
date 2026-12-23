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

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable
    from typing import Any

#: Starting a program costs energy, so an answer is used for some time.
BATTERY_SECONDS = 60.0
_POWER_SUPPLY = "/sys/class/power_supply"
_SHARED_STORAGE = "/storage/emulated/0"

_lock = threading.Lock()
_kept: dict[str, tuple[float, Any]] = {}


def is_android() -> bool:
    return sys.platform == "android" or "ANDROID_ROOT" in os.environ


def battery(max_age: float = BATTERY_SECONDS) -> dict[str, Any]:
    """``percent``, ``charging``, ``status``, ``plugged`` and ``temperature``.

    Empty if the phone does not tell, or if this is not a phone.
    """
    found: dict[str, Any] = _keep("battery", max_age, _read_battery)
    return found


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
    """``total`` and ``free`` bytes of the app's own and of the shared storage."""
    found = {}
    for name, path in (("own", os.path.expanduser("~")), ("shared", _SHARED_STORAGE)):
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
    clock = getattr(time, "CLOCK_BOOTTIME", None)
    if clock is not None:
        facts = {**facts, "running_seconds": round(time.clock_gettime(clock))}
    return facts


def _read_battery() -> dict[str, Any]:
    if termux.is_available():
        try:
            answer = termux.ask("termux-battery-status")
        except ToolError:
            answer = None
        if isinstance(answer, dict) and "percentage" in answer:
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
    return _battery_of_kernel()


def _battery_of_kernel() -> dict[str, Any]:
    """The battery as the kernel sees it. Newer versions of Android forbid it."""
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
        }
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
    now = time.monotonic()
    with _lock:
        known = _kept.get(name)
    if known is not None and now - known[0] < seconds:
        return known[1]
    value = read()
    with _lock:
        _kept[name] = time.monotonic(), value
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
