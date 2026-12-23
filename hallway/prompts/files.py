"""Prompts as files: texts in a folder, which can be edited at any time.

The name of the file is the name of the prompt. A header says more about it if
necessary, and everything else is the text::

    ---
    description: Makes a plan for the day from my notes
    arguments:
      day: Which day
    ---
    These are my notes:

    {{ read("notes/todo.md") }}

    Make a plan for {{ day }}.

The server fills them in itself. They need no process of their own, because
they can only reach what the server offers anyway, and change nothing.
"""

from __future__ import annotations

import os
import re

from ..kit.inline import InlineTarget
from ..registry.folder import Folder
from ..registry.registry import Entry

TYPE_CHECKING = False
if TYPE_CHECKING:
    from typing import Any

    from ..server.context import RequestContext
    from .prompt import TextPrompt
    from .template import Template

SUFFIX = ".md"
_KEYS = ("title", "description", "arguments", "tool", "max_text", "timeout")
_NOT_IN_NAMES = re.compile(r"[^\w.-]+")


class PromptFolder(Folder):
    """Publishes the prompts in a directory.

    Files that start with an underscore are no prompts, but others can include
    them: ``{% include "persona" %}`` puts ``_persona.md`` in its place.
    """

    def __init__(self, path: str, *, priority: int = 10, timeout: float | None = 30.0) -> None:
        super().__init__(path, self._load, suffix=SUFFIX, priority=priority)
        self._timeout = timeout

    def units(self) -> list[str]:
        return [path for path in super().units() if os.path.isfile(path)]

    def _load(self, path: str, fingerprint: str) -> tuple[list[Entry], dict[str, Any]]:
        prompt = read_prompt(path, is_named=True)
        target = InlineTarget(prompt, seconds=self._timeout)
        return [Entry("prompt", prompt.definition(), extra=prompt.extra(), target=target)], {}

    def bind(self, path: str, fingerprint: str, info: dict[str, Any], entries: list[Entry]) -> None:
        for entry in entries:
            entry.target = _FileTarget(path, self._timeout)


class _FileTarget:
    """Reads the file of a prompt when it is needed for the first time."""

    __slots__ = ("_path", "_seconds", "_target")

    def __init__(self, path: str, seconds: float | None) -> None:
        self._path = path
        self._seconds = seconds
        self._target: InlineTarget | None = None

    def serve(
        self, params: dict[str, Any], request: RequestContext, action: str = "handle"
    ) -> dict[str, Any]:
        if self._target is None:
            self._target = InlineTarget(read_prompt(self._path), seconds=self._seconds)
        return self._target.serve(params, request, action)


def read_prompt(path: str, *, is_named: bool = False) -> TextPrompt:
    """Read the file of a prompt. Raises :class:`TemplateError` if it has a mistake.

    ``is_named`` says that whoever reports the error names the file anyway.
    """
    from .expressions import TemplateError

    file = os.path.basename(path)
    try:
        return _read_prompt(path, file)
    except TemplateError as exc:
        exc.name = exc.name or file
        if is_named and exc.name == file:
            exc.name = ""
        raise


def _read_prompt(path: str, file: str) -> TextPrompt:
    from . import header
    from .expressions import TemplateError
    from .filters import similar
    from .prompt import TextPrompt

    stem = os.path.splitext(file)[0]
    facts, text, line = header.split(_read(path))
    for key in facts:
        if key not in _KEYS:
            raise TemplateError(
                f"the header has the unknown name {key!r}{similar(key, _KEYS)}", 0, file
            )
    arguments = facts.get("arguments")
    if isinstance(arguments, list) and all(isinstance(each, str) for each in arguments):
        arguments = dict.fromkeys(arguments)
    elif isinstance(arguments, list) and all(isinstance(each, dict) for each in arguments):
        # The protocol has a list, in which each argument says its name.
        arguments = {each.pop("name", None): each for each in arguments}
    if arguments is not None and (not isinstance(arguments, dict) or None in arguments):
        raise TemplateError("arguments: write a name and a description in each line", 0, file)
    if not text.strip():
        raise TemplateError("there is no text", 0, file)
    name = _NOT_IN_NAMES.sub("_", stem).strip("_") or stem
    title = facts.get("title") or (stem if name != stem else None)
    return TextPrompt(
        name.lower(),
        text,
        title=title,
        description=facts.get("description"),
        arguments=arguments,
        tool=_flag(facts, "tool", file),
        max_text=_number(facts, "max_text", file),
        timeout=_number(facts, "timeout", file),
        part=_Parts(os.path.dirname(path)),
        file=file,
        line=line,
    )


class _Parts:
    """Finds what a prompt includes in the same folder: ``_name.md``."""

    def __init__(self, folder: str, above: tuple[str, ...] = ()) -> None:
        self._folder = folder
        self._above = above

    def __call__(self, name: str) -> Template | None:
        from . import header
        from .expressions import TemplateError
        from .template import Template

        path = os.path.join(self._folder, f"_{name}{SUFFIX}")
        if os.sep in name or not os.path.isfile(path):
            return None
        file = os.path.basename(path)
        if name in self._above:
            circle = ", ".join((*self._above, name))
            raise TemplateError(f"these files include each other in a circle: {circle}")
        _, text, line = header.split(_read(path))
        part = _Parts(self._folder, (*self._above, name))
        return Template(text, file, part=part, line=line)


def _read(path: str) -> str:
    from .expressions import TemplateError

    with open(path, encoding="utf-8") as file:
        try:
            return file.read()
        except UnicodeDecodeError:
            raise TemplateError("this is not UTF-8 text", 0, os.path.basename(path)) from None


def _flag(facts: dict[str, Any], key: str, file: str) -> bool:
    from .expressions import TemplateError

    value = facts.get(key) or "false"
    if value in ("true", "yes", "false", "no"):
        return value in ("true", "yes")
    raise TemplateError(f"{key} must be true or false, not {value!r}", 0, file)


def _number(facts: dict[str, Any], key: str, file: str) -> int | None:
    from .expressions import TemplateError

    value = facts.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or not value.isdigit() or not int(value):
        raise TemplateError(f"{key} must be a number, not {value!r}", 0, file)
    return int(value)
