"""Talking to a person at a terminal."""

from __future__ import annotations

import os
import sys

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Collection
    from typing import Any

    from ..home import Home

_STYLES = {"bold": "1", "dim": "2", "red": "31", "green": "32", "yellow": "33"}


def styled(text: str, style: str, stream: Any = None) -> str:
    """Colour a text, unless it goes into a file."""
    stream = stream or sys.stdout
    if os.environ.get("NO_COLOR") or not stream.isatty():
        return text
    return f"\x1b[{_STYLES[style]}m{text}\x1b[0m"


def width() -> int:
    from shutil import get_terminal_size

    return max(30, min(100, get_terminal_size().columns))


def wrap(text: str, indent: str = "") -> str:
    from textwrap import fill

    return "\n".join(
        fill(line, width(), initial_indent=indent, subsequent_indent=indent)
        for line in text.split("\n")
    )


def report(level: str, component: str, message: str) -> None:
    """Shows log messages to somebody who develops a plugin."""
    if component == "plugin":
        text = "\n".join(f"  | {line}" for line in message.split("\n"))
        print(styled(text, "dim", sys.stderr), file=sys.stderr)
    elif level in ("warning", "error"):
        print(styled(message, "yellow", sys.stderr), file=sys.stderr)


def tell_server(home: Home, *, quiet: bool = False, only: Collection[str] = ()) -> int:
    """Say what the server in the background makes of a new setting.

    By asking, it also notices that there is one. ``only`` these problems matter.
    """
    from ..background import control

    facts = control.status(home.path)
    if facts is None or "since" not in facts or quiet:
        return 0
    if facts["starting_again"]:
        print("The server in the background starts again to use it.")
        return 0
    problems = facts["problems"]
    if only:
        problems = {name: problem for name, problem in problems.items() if name in only}
    for problem in problems.values():
        print(styled(f"The server in the background: {problem}", "red"))
    if not problems:
        print("The server in the background uses it now.")
    return 1 if problems else 0


# -- questions of a tool -------------------------------------------------


def answer_form(params: dict[str, Any]) -> dict[str, Any]:
    """Answers ``elicitation/create`` by asking the user."""
    print(styled(params.get("message", ""), "bold", sys.stderr), file=sys.stderr)
    schema = params.get("requestedSchema") or {}
    fields = schema.get("properties") or {}
    required = schema.get("required") or []
    try:
        if not fields:
            agreed = _read("[y/n] ").lower() in ("y", "yes")
            return {"action": "accept", "content": {}} if agreed else {"action": "decline"}
        content = {}
        for name, field in fields.items():
            value = _ask(name, field, name in required)
            if value is not None:
                content[name] = value
        return {"action": "accept", "content": content}
    except (EOFError, KeyboardInterrupt):
        print(file=sys.stderr)
        return {"action": "cancel"}


def answer_url(params: dict[str, Any]) -> dict[str, Any]:
    """Answers ``elicitation/create`` with a page that the user has to open."""
    url = str(params.get("url", ""))
    print(styled(params.get("message", ""), "bold", sys.stderr), file=sys.stderr)
    print(url, file=sys.stderr)
    if not url.startswith(("https://", "http://")):
        print("This is not the address of a web page.", file=sys.stderr)
        return {"action": "decline"}
    try:
        if _read("Open this page? [y/n] ").lower() not in ("y", "yes"):
            return {"action": "decline"}
    except (EOFError, KeyboardInterrupt):
        print(file=sys.stderr)
        return {"action": "cancel"}
    if not _open(url):
        print("Please open it yourself.", file=sys.stderr)
    return {"action": "accept"}


def _open(url: str) -> bool:
    import subprocess
    from shutil import which

    for command in ("termux-open-url", "xdg-open", "open"):
        path = which(command)
        if path is not None:
            try:
                done = subprocess.run([path, url], capture_output=True, timeout=10, check=False)
            except (OSError, subprocess.TimeoutExpired):
                return False
            return done.returncode == 0
    return False


def answer_sample(params: dict[str, Any]) -> dict[str, Any]:
    """Plays the part of the language model."""
    print(styled("The tool asks the language model:", "bold", sys.stderr), file=sys.stderr)
    for message in params.get("messages", ()):
        content = message.get("content")
        for part in content if isinstance(content, list) else [content]:
            print(wrap(str(part.get("text", part)), "  "), file=sys.stderr)
    try:
        text = _read("What does it answer? ")
    except EOFError:
        text = ""
    return {
        "role": "assistant",
        "content": {"type": "text", "text": text},
        "model": "a person",
        "stopReason": "endTurn",
    }


def _ask(name: str, field: dict[str, Any], required: bool) -> Any:
    """Ask for one value until it fits. None if there is none."""
    from ..registry.schema import Schema
    from ..tools.repair import repair

    schema = {"type": "object", "properties": {name: field}, "required": [name]}
    checker = Schema(schema)
    choices = field.get("enum") or [c.get("const") for c in field.get("oneOf", ())]
    label = field.get("title") or field.get("description") or name
    hints = [str(choice) for choice in choices]
    if field.get("type") == "boolean":
        hints = ["yes", "no"]
    default = field.get("default")
    details = f" ({', '.join(hints)})" if hints else ""
    details += f" [{default}]" if default is not None else "" if required else " [skip]"
    while True:
        text = _read(f"{label}{details}: ")
        if not text and (default is not None or not required):
            return default
        value = repair({name: text}, schema)
        problems = checker.problems(value) if text else ["An answer is needed."]
        if not problems:
            return value[name]
        print(styled(str(problems[0]), "red", sys.stderr), file=sys.stderr)


def _read(prompt: str) -> str:
    # The result of the tool goes to standard output, so the questions do not.
    print(prompt, end="", file=sys.stderr, flush=True)
    line = sys.stdin.readline()
    if not line:
        raise EOFError
    return line.strip()
