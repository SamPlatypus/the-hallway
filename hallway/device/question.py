"""Asking the user with a notification.

Whoever needs an answer may run in the background, where nothing can be shown.
Android even keeps programs there from opening a window. A notification with
buttons always works, if Termux:API is installed.
"""

from __future__ import annotations

import os
import time

from . import termux

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from ..server.cancel import CancelToken

#: Android does not show more buttons.
MAX_CHOICES = 3
#: How often to look for the answer. This only happens while a question is open.
_INTERVAL = 0.3


def is_possible() -> bool:
    return termux.program("termux-notification") is not None


def ask(
    title: str,
    text: str,
    choices: Sequence[str],
    *,
    seconds: float = 60.0,
    cancel: CancelToken | None = None,
) -> str | None:
    """Ask a question with up to three possible answers.

    Returns the one that the user has chosen, or None if there was no answer in
    time or the notification was wiped away. Raises
    :class:`~hallway.errors.ToolError` if it cannot be shown.
    """
    if not 1 <= len(choices) <= MAX_CHOICES:
        raise ValueError(f"there must be 1 to {MAX_CHOICES} choices")
    found = _show(title, text, [(choice, _write) for choice in choices], seconds, cancel)
    return None if found is None else choices[found[0]]


def ask_text(
    title: str,
    text: str,
    *,
    button: str = "Answer",
    skip: str = "",
    seconds: float = 60.0,
    cancel: CancelToken | None = None,
) -> str | None:
    """Ask for something that the user types into the notification.

    Returns None like :func:`ask`. ``skip`` is another button, which returns an
    empty text.
    """
    buttons = [(button, _write_reply)]
    if skip:
        buttons.append((skip, _write))
    found = _show(title, text, buttons, seconds, cancel)
    if found is None:
        return None
    return _typed(found[1]) if found[0] == 0 else ""


def _show(
    title: str,
    text: str,
    buttons: Sequence[tuple[str, Callable[[str, int], str]]],
    seconds: float,
    cancel: CancelToken | None,
) -> tuple[int, str] | None:
    """Show a notification and wait for what its buttons write into a file.

    That is the number of the button, and what was typed. None if there is no answer.
    """
    number = os.urandom(8).hex()
    # A button runs a command in Termux. All it does is to write into a file.
    folder = os.environ.get("TMPDIR") or "/tmp"
    path = os.path.join(folder, f"hallway-answer-{number}")
    name = f"hallway-{number}"
    arguments = ["--id", name, "--title", _as_argument(title), "--content", text]
    arguments += ["--priority", "high"]
    for index, (label, action) in enumerate(buttons):
        arguments += [f"--button{index + 1}", _as_argument(label)]
        arguments += [f"--button{index + 1}-action", action(path, index)]
    arguments += ["--on-delete", _write(path, _DISMISSED)]
    try:
        termux.do("termux-notification", *arguments, seconds=10)
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if cancel is not None:
                cancel.raise_if_cancelled()
            answer = _read(path)
            if answer is not None:
                return None if answer[0] == _DISMISSED else answer
            time.sleep(_INTERVAL)
        return None
    finally:
        _remove(name, path)


def _as_argument(text: str) -> str:
    """The app takes a backslash at the end for one that belongs to the quotation mark."""
    return text.rstrip("\\") or " "


_DISMISSED = -1
#: Comes last, so that nobody reads half an answer.
_END = "."


def _write(path: str, number: int) -> str:
    from shlex import quote

    return f"printf '%s\\n' {number} {_END} > {quote(path)}"


def _write_reply(path: str, number: int) -> str:
    """The app replaces ``$REPLY`` by the answer, in quotation marks.

    To the shell, a ``$`` in there would still mean something. In a document like
    this, nothing does. All that is used is a part of the shell, because the
    action does not know where programs are.
    """
    from shlex import quote

    mark = f"END-{os.urandom(8).hex()}"
    lines = 'while IFS= read -r line; do printf "%s\\n" "$line"; done'
    return f"{lines} > {quote(path)} <<'{mark}'\n{number}\n$REPLY\n{_END}\n{mark}\n"


def _typed(answer: str) -> str:
    """Undo what the app has done to the answer."""
    if len(answer) >= 2 and answer[0] == answer[-1] == '"':
        answer = answer[1:-1].replace('\\"', '"')
    return answer.strip()


def _read(path: str) -> tuple[int, str] | None:
    try:
        with open(path, encoding="utf-8", errors="replace") as file:
            text = file.read()
    except OSError:
        return None
    end = f"\n{_END}\n"
    if not text.endswith(end):
        return None
    number, _, typed = text[: -len(end)].partition("\n")
    return int(number), typed


def _remove(name: str, path: str) -> None:
    from ..errors import ToolError

    try:
        termux.call("termux-notification-remove", name, seconds=5)
    except ToolError:
        pass  # it was never shown, or the user can wipe it away
    try:
        os.unlink(path)
    except OSError:
        pass
