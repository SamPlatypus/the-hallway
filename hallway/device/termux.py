"""The programs of Termux:API, which reach what only Android apps may use.

They come in two parts: the package ``termux-api`` with the programs, and the
app Termux:API, which does the work. If the app is missing or Android has put
it to sleep, a program waits forever. So there is a time limit, and after a
program has not answered, it is left alone for a while.
"""

from __future__ import annotations

import os
import threading
import time

from ..errors import ToolError
from . import programs
from .paths import is_termux

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Sequence
    from typing import Any

    from ..server.cancel import CancelToken

#: How long to wait before trying again what has not answered.
PAUSE_SECONDS = 300.0
#: What sessions of Termux load into every program, now and in older versions.
_LIBRARIES = ("libtermux-exec-ld-preload.so", "libtermux-exec.so")

_lock = threading.Lock()
_silent: dict[str, float] = {}


def program(name: str) -> str | None:
    """The full path of a program that belongs to Termux, or None."""
    return programs.find(name)


def like_a_session(environment: dict[str, str]) -> dict[str, str]:
    """The variables for a program that can start whatever a session of Termux can.

    Many programs begin with a line such as ``#!/usr/bin/env node``, and Android has
    no such file. So sessions of Termux load a library that finds the right one. What
    Termux:Boot, Tasker or Android's scheduler start does not have it.
    """
    if "LD_PRELOAD" in environment or not is_termux():
        return environment
    folder = os.path.join(environment.get("PREFIX", ""), "lib")
    for path in (os.path.join(folder, name) for name in _LIBRARIES):
        if os.path.exists(path):
            wanted = {**environment, "LD_PRELOAD": path}
            try:
                # There are phones on which nothing can be started with it.
                if programs.run(["env", "true"], env=wanted, seconds=5).code == 0:
                    return wanted
            except (OSError, programs.TooSlow):
                pass
    return environment


def is_available() -> bool:
    """Whether the programs are installed. The app may still be missing."""
    return program("termux-battery-status") is not None


def call(
    name: str,
    *arguments: str,
    seconds: float = 5.0,
    text: str | None = None,
    cancel: CancelToken | None = None,
) -> str:
    """Run a program and return what it prints.

    ``text`` is given to its standard input. Raises :class:`ToolError` with an
    explanation that helps to install what is missing.
    """
    path = program(name)
    if path is None:
        package = "termux-tools" if name == "termux-open" else "termux-api"
        raise ToolError(f"{name} is missing. In Termux, run: pkg install {package}")
    with _lock:
        since = time.monotonic() - _silent.get(name, -PAUSE_SECONDS)
    if since < PAUSE_SECONDS:
        raise ToolError(_no_answer(name))
    try:
        found = programs.run([path, *arguments], text=text, seconds=seconds, cancel=cancel)
    except OSError as exc:
        raise ToolError(f"{name} cannot be started: {exc.strerror}") from exc
    except programs.TooSlow:
        with _lock:
            _silent[name] = time.monotonic()
        raise ToolError(_no_answer(name)) from None
    if found.code != 0:
        problem = found.messages.strip() or found.text
        raise ToolError(f"{name} failed: {problem[:300] or found.code}")
    return found.text


def ask(name: str, *arguments: str, seconds: float = 5.0, cancel: CancelToken | None = None) -> Any:
    """Like :func:`call` for programs that answer with JSON."""
    import json

    output = call(name, *arguments, seconds=seconds, cancel=cancel)
    try:
        answer = json.loads(output) if output else None
    except ValueError:
        raise ToolError(f"{name} answered: {output[:300]}") from None
    if isinstance(answer, dict) and set(answer) <= {"error", "API_ERROR"} and answer:
        raise ToolError(_what_is_wrong(name, str(next(iter(answer.values())))))
    return answer


def do(
    name: str,
    *arguments: str,
    seconds: float = 5.0,
    text: str | None = None,
    cancel: CancelToken | None = None,
) -> None:
    """Like :func:`call` for programs that do something and say nothing.

    Many of them report success even if it did not work, and only write why.
    """
    output = call(name, *arguments, seconds=seconds, text=text, cancel=cancel)
    if output.startswith("{"):
        import json

        try:
            answer = json.loads(output)
        except ValueError:
            return
        if isinstance(answer, dict) and answer.get("error"):
            raise ToolError(_what_is_wrong(name, str(answer["error"])))
    elif output[:5].lower() == "error":
        raise ToolError(f"{name}: {output[5:].lstrip(': ')[:300]}")


def _what_is_wrong(name: str, message: str) -> str:
    if "grant the following permission" in message:
        wanted = message.rpartition(":")[2].replace("android.permission.", "").strip()
        return (
            f"Termux:API needs a permission first ({wanted}). Android asks for it on the screen "
            "of the phone. Allow it and try again."
        )
    return f"{name}: {message}"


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
