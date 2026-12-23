"""The programs of Termux:API, which reach what only Android apps may use.

They come in two parts: the package ``termux-api`` with the programs, and the
app Termux:API, which does the work. If the app is missing or Android has put
it to sleep, a program waits forever. So there is a time limit, and after a
program has not answered, it is left alone for a while.
"""

from __future__ import annotations

import contextlib
import os
import signal
import threading
import time

from ..errors import ToolError

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Sequence
    from typing import Any

#: How long to wait before trying again what has not answered.
PAUSE_SECONDS = 300.0

_lock = threading.Lock()
_silent: dict[str, float] = {}


def program(name: str) -> str | None:
    """The full path of a program that belongs to Termux, or None."""
    for folder in os.environ.get("PATH", "").split(os.pathsep):
        path = os.path.join(folder, name)
        if folder and os.access(path, os.X_OK):
            return path
    return None


def is_available() -> bool:
    """Whether the programs are installed. The app may still be missing."""
    return program("termux-battery-status") is not None


def call(name: str, *arguments: str, seconds: float = 5.0, text: str | None = None) -> str:
    """Run a program and return what it prints.

    ``text`` is given to its standard input. Raises :class:`ToolError` with an
    explanation that helps to install what is missing.
    """
    import subprocess

    path = program(name)
    if path is None:
        raise ToolError(f"{name} is missing. In Termux, run: pkg install termux-api")
    with _lock:
        since = time.monotonic() - _silent.get(name, -PAUSE_SECONDS)
    if since < PAUSE_SECONDS:
        raise ToolError(_no_answer(name))
    try:
        process = subprocess.Popen(
            [path, *arguments],
            stdin=subprocess.DEVNULL if text is None else subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
    except OSError as exc:
        raise ToolError(f"{name} cannot be started: {exc.strerror}") from exc
    try:
        output, errors = process.communicate(
            None if text is None else text.encode(), timeout=seconds
        )
    except subprocess.TimeoutExpired:
        with _lock:
            _silent[name] = time.monotonic()
        raise ToolError(_no_answer(name)) from None
    finally:
        # The programs are scripts that start another program. End both.
        if process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            process.wait()
        for pipe in (process.stdout, process.stderr):
            if pipe is not None:
                pipe.close()
    answer = output.decode("utf-8", "replace").strip()
    if process.returncode != 0:
        problem = errors.decode("utf-8", "replace").strip() or answer
        raise ToolError(f"{name} failed: {problem[:300] or process.returncode}")
    return answer


def ask(name: str, *arguments: str, seconds: float = 5.0) -> Any:
    """Like :func:`call` for programs that answer with JSON."""
    import json

    output = call(name, *arguments, seconds=seconds)
    try:
        answer = json.loads(output) if output else None
    except ValueError:
        raise ToolError(f"{name} answered: {output[:300]}") from None
    if isinstance(answer, dict) and set(answer) <= {"error", "API_ERROR"} and answer:
        raise ToolError(f"{name}: {next(iter(answer.values()))}")
    return answer


def forget_silence(names: Sequence[str] = ()) -> None:
    """Try again what has not answered, for example after the app was installed."""
    with _lock:
        for name in names or list(_silent):
            _silent.pop(name, None)


def _no_answer(name: str) -> str:
    return (
        f"{name} does not answer. Is the app Termux:API installed, from the same source as "
        "Termux, and has it been opened once?"
    )
