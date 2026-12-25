"""Finds out which kind of connector the settings mean, and loads it.

``use`` names it: one of :data:`KINDS`, a file in the folder ``connectors`` of the
home, or a class in an installed package, such as ``my_lamps:Lamp``. Without
``use``, the settings speak for themselves. That way, the entries that other
programs have for their MCP servers work here as they are.
"""

from __future__ import annotations

import os
from importlib import import_module

from ..errors import ConfigError
from .base import Connector

TYPE_CHECKING = False
if TYPE_CHECKING:
    from typing import Any

#: The kinds that come with Hallway: where they are, and what they are good for.
KINDS = {
    "mcp": ("mcp:McpServer", "Another MCP server: a program, a socket or an address"),
    "program": ("program:Program", "A program as a tool, without writing code"),
    "web": ("web:WebService", "Requests to a web service in the local network as tools"),
    "phone": ("phone:Phone", "The phone itself: notifications, flashlight, timer, speech ..."),
    "folder": ("folder:Folder", "Sends events when files in a folder appear or change"),
    "clock": ("clock:Clock", "Sends an event at certain times"),
}

_NUMBER = {"type": "number", "minimum": 0}
_TEXTS = {"type": "array", "items": {"type": "string", "minLength": 1}}
#: What can be set for every kind.
COMMON: dict[str, Any] = {
    "type": "object",
    "properties": {
        "use": {
            "type": "string",
            "minLength": 1,
            "description": "The kind of connector, if the other settings do not say it",
        },
        "disabled": {"type": "boolean", "description": "Leave it unplugged"},
        "prefix": {
            "type": "string",
            "pattern": "^[A-Za-z0-9_.-]{0,60}$",
            "description": "What the names of its tools begin with. Usually its own name",
        },
        "tools": {
            "anyOf": [_TEXTS, {"type": "object", "additionalProperties": {"type": "string"}}],
            "description": "Only these tools. As an object, each one with its own description",
        },
        "also": {
            **_TEXTS,
            "description": "Tools that are only there if they are named, like the photo of a phone",
        },
        "resources": {"type": "boolean", "description": "Whether to offer its resources"},
        "prompts": {"type": "boolean", "description": "Whether to offer its prompts"},
        "timeout": {
            "type": "number",
            "exclusiveMinimum": 0,
            "description": "Seconds until a call of a tool is ended",
        },
        "idle_seconds": {
            **_NUMBER,
            "description": "Seconds until the connection is closed if nobody uses it, 0 for never",
        },
    },
}


class Common:
    """The settings that every connector has."""

    __slots__ = tuple(COMMON["properties"])

    use: str | None
    disabled: bool | None
    prefix: str | None
    tools: list[str] | dict[str, str] | None
    also: list[str] | None
    resources: bool | None
    prompts: bool | None
    timeout: float | None
    idle_seconds: float | None

    def __init__(self, settings: dict[str, Any]) -> None:
        from ..registry.schema import Schema

        problems = Schema(COMMON).problems(settings)
        if problems:
            raise ConfigError("; ".join(str(problem) for problem in problems))
        for name in self.__slots__:
            setattr(self, name, settings.get(name))


def split(settings: dict[str, Any]) -> tuple[Common, dict[str, Any]]:
    """The settings that all kinds have, and the others."""
    common = Common(settings)
    return common, {key: value for key, value in settings.items() if key not in Common.__slots__}


def kind_of(name: str, settings: dict[str, Any], folder: str = "") -> str:
    """The kind of the connector with this name. Raises :class:`ConfigError`."""
    given = settings.get("use")
    if given:
        return str(given)
    if "run" in settings:
        return "program"
    if "url" in settings and ("requests" in settings or "openapi" in settings):
        return "web"
    if any(key in settings for key in ("command", "url", "socket", "serverUrl", "httpUrl")):
        return "mcp"
    if name in KINDS or os.path.exists(_file(folder, name)):
        return name
    raise ConfigError(
        'it is not clear what it is. Give it a "command" or a "url" for an MCP server, "run" for '
        f'a program, or "use" with one of these: {", ".join(available(folder))}'
    )


def _file(folder: str, kind: str) -> str:
    return os.path.join(folder, f"{kind}.py") if folder and kind.isidentifier() else ""


def find(kind: str, folder: str = "") -> tuple[type[Connector], str]:
    """The class for a kind, and the file it comes from if that is one of the user's own.

    Raises :class:`ConfigError` if there is none, or if it cannot be loaded.
    """
    from ..kit.failure import explain

    path = _file(folder, kind)
    if path and os.path.exists(path):
        return load(path), path
    where = KINDS.get(kind, (kind, ""))[0]
    module, colon, name = where.partition(":")
    if not colon:
        from ..prompts.filters import similar

        raise ConfigError(f"there is no kind of connector called {kind}{similar(kind, KINDS)}")
    try:
        if kind in KINDS:
            found = getattr(import_module(f"{__package__}.{module}"), name)
        else:
            found = getattr(import_module(module), name)
    except Exception as exc:
        raise ConfigError(f"{kind} cannot be loaded: {explain(exc)}") from exc
    if not (isinstance(found, type) and issubclass(found, Connector)):
        raise ConfigError(f"{kind} is not a class that derives from hallway.Connector")
    return found, ""


def load(path: str) -> type[Connector]:
    """The connector in a file. Raises :class:`ConfigError`."""
    from ..kit.failure import explain
    from ..kit.item import snake_case
    from ..kit.loader import load_module

    stem = os.path.splitext(os.path.basename(path))[0]
    try:
        module = load_module(path, f"hallway_connector_{stem}")
    except Exception as exc:
        raise ConfigError(f"{os.path.basename(path)} cannot be loaded: {explain(exc)}") from exc
    found = [
        thing
        for thing in vars(module).values()
        if isinstance(thing, type)
        and issubclass(thing, Connector)
        and thing.__module__ == module.__name__
        and not vars(thing).get("abstract", False)
    ]
    chosen = [cls for cls in found if snake_case(cls.__name__) == stem] if len(found) > 1 else found
    if not chosen:
        what = "more than one class" if found else "no class"
        raise ConfigError(
            f"{os.path.basename(path)} contains {what} that derives from hallway.Connector"
        )
    return chosen[0]


def own_kinds(folder: str) -> list[str]:
    """The kinds of the user: the names of the files in this folder."""
    try:
        names = sorted(name[:-3] for name in os.listdir(folder) if name.endswith(".py"))
    except OSError:
        return []  # there is no such folder yet
    return [n for n in names if not n.startswith(("_", ".", "test_")) and not n.endswith("_test")]


def available(folder: str = "") -> dict[str, str]:
    """All kinds that can be plugged in, with a short description. Runs no code."""
    from ..kit.docstring import parse

    found = {kind: text for kind, (_, text) in KINDS.items()}
    for name in own_kinds(folder) if folder else ():
        import ast

        text = ""
        try:
            with open(os.path.join(folder, f"{name}.py"), "rb") as file:
                tree = ast.parse(file.read())
        except (OSError, SyntaxError, ValueError):
            text = "(cannot be read)"
        else:
            classes = [ast.get_docstring(n) for n in tree.body if isinstance(n, ast.ClassDef)]
            texts = [parse(each)[0] for each in (*classes, ast.get_docstring(tree)) if each]
            text = texts[0].split("\n")[0] if texts else ""
        found[name] = text
    return found
