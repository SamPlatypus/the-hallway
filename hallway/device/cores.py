"""The cores of the processor. Phones have slow ones that need little energy, and fast ones."""

from __future__ import annotations

import os

_CORES = "/sys/devices/system/cpu"
#: Where the speed of a core can be read, and from which part of the top speed on it
#: is a fast one. The first is about what a core achieves, the second only about its
#: clock. So with the second, a slow core seems to be faster than it is.
_SPEEDS = (("cpu_capacity", 0.5), ("cpufreq/cpuinfo_max_freq", 0.7))


def economical_cores() -> tuple[int, ...]:
    """The cores that need the least energy. Empty if all are alike."""
    speeds, _ = _speeds()
    slowest = min(speeds.values(), default=0)
    chosen = tuple(core for core, speed in speeds.items() if speed == slowest)
    return chosen if len(chosen) < len(speeds) else ()


def fast_cores() -> tuple[int, ...]:
    """The cores for work that is divided evenly, where the slowest one would hold up all.

    Empty if the system does not tell.
    """
    speeds, limit = _speeds()
    fastest = max(speeds.values(), default=0)
    return tuple(core for core, speed in speeds.items() if speed >= fastest * limit)


def _speeds() -> tuple[dict[int, int], float]:
    """Of the cores that this program may use. Android may forbid some of them, and says so."""
    for name, limit in _SPEEDS:
        try:
            cores = sorted(os.sched_getaffinity(0))
            return {core: _read(core, name) for core in cores}, limit
        except (OSError, ValueError, AttributeError):
            continue
    return {}, 1.0


def _read(core: int, name: str) -> int:
    with open(f"{_CORES}/cpu{core}/{name}", encoding="ascii") as file:
        return int(file.read())
