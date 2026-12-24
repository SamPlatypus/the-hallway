"""Limits that the kernel enforces for a plugin's process. Runs inside it."""

from __future__ import annotations

import os

#: Enough for a plugin, and it stops one that forgets to close its files.
MAX_OPEN_FILES = 1024


def apply(*, memory: int | None, file_size: int, cores: tuple[int, ...] = ()) -> bool:
    """Limit this process and everything it starts.

    ``cores`` are the only ones that it may use, unless there are none. Returns
    whether the kernel enforces the memory limit. If not, the server has to watch
    the process.
    """
    import resource

    _limit(resource.RLIMIT_CORE, 0)
    _limit(resource.RLIMIT_NOFILE, MAX_OPEN_FILES)
    _limit(resource.RLIMIT_FSIZE, file_size)
    _step_back()
    if cores:
        try:
            os.sched_setaffinity(0, cores)
        except (OSError, AttributeError):
            pass  # Android has given this app other ones
    if memory is None:
        return False
    # RLIMIT_AS would be the obvious choice, but Android's memory allocator and
    # thread stacks reserve far more addresses than they use. RLIMIT_DATA
    # counts only what can be written to.
    _limit(resource.RLIMIT_DATA, memory)
    return _is_limited(memory)


def _limit(which: int, value: int) -> None:
    import resource

    _soft, hard = resource.getrlimit(which)
    if hard != resource.RLIM_INFINITY:
        value = min(value, hard)
    try:
        resource.setrlimit(which, (value, value))
    except (OSError, ValueError):
        pass


def _step_back() -> None:
    """Let the language model and the user interface go first.

    If memory runs out, it is also better to lose a plugin than the model.
    """
    try:
        os.nice(5)
    except OSError:
        pass
    try:
        with open("/proc/self/oom_score_adj", "r+", encoding="ascii") as file:
            score = int(file.read())
            file.seek(0)
            file.write(str(min(1000, max(score, 0) + 300)))
    except (OSError, ValueError):
        pass


def _is_limited(memory: int) -> bool:
    """Try to reserve more than allowed. Nothing is really used."""
    import mmap

    try:
        area = mmap.mmap(-1, memory, flags=mmap.MAP_PRIVATE | mmap.MAP_ANONYMOUS)
    except (OSError, ValueError, MemoryError):
        return True
    area.close()
    return False


def resident_kb(pid: int | None = None) -> int:
    """How much memory a process uses right now, or 0 if unknown. Usually this one."""
    try:
        with open(f"/proc/{pid or 'self'}/statm", "rb") as file:
            pages = int(file.read().split()[1])
        return pages * os.sysconf("SC_PAGE_SIZE") // 1024
    except (OSError, ValueError, IndexError):
        return 0
