"""``NEEDS``: what a plugin wants to use.

A plugin says so in a constant near the top of its file::

    NEEDS = {
        "read": ["documents:", "~/recipes"],     # see hallway/device/paths.py
        "write": ["~/notes"],                    # includes reading
        "network": ["192.168.1.20"],             # or True for everything
        "programs": ["termux-battery-status"],   # or True for all
        "env": ["LAMP_TOKEN"],                   # environment variables
        "resources": ["device://battery"],       # of this server, or "device://*"
        "tools": ["list_files"],                 # of this server, or True for all
        "prompts": ["persona"],
        "events": ["home.*"],                    # that it sends, or True for all
        "memory_mb": 512,
    }

It is written out in full, so that it can be read without running the plugin.
Whatever is not listed is refused. A plugin without ``NEEDS`` can calculate and
use its own data directory, which is enough for surprisingly many.
"""

from __future__ import annotations

import os

from ..device.paths import expand_path, folders_behind, is_place
from ..errors import NotFound, ToolError

TYPE_CHECKING = False
if TYPE_CHECKING:
    from typing import Any

_USES = {"resource": "resources", "tool": "tools", "prompt": "prompts", "event": "events"}
_KEYS = ("read", "write", "network", "programs", "env", *_USES.values(), "memory_mb")
#: Python itself needs about 10 MB, and a plugin that needs more than the upper
#: bound does not fit on a phone next to a language model.
MIN_MEMORY_MB = 32
MAX_MEMORY_MB = 4096


class Needs:
    """The checked content of ``NEEDS``."""

    __slots__ = _KEYS

    env: list[str]
    read: list[str]
    write: list[str]
    network: list[str] | bool
    programs: list[str] | bool
    resources: list[str] | bool
    tools: list[str] | bool
    prompts: list[str] | bool
    events: list[str] | bool
    memory_mb: int | None

    def __init__(self, raw: Any = None) -> None:
        raw = {} if raw is None else raw
        if not isinstance(raw, dict):
            raise ValueError("NEEDS must be a dict")
        for key in raw:
            if key not in _KEYS:
                raise ValueError(f"NEEDS: {key!r} is unknown; use {', '.join(_KEYS)}")
        self.read = _paths(raw, "read")
        self.write = _paths(raw, "write")
        self.env = _names(raw, "env")
        self.network = _names_or_all(raw, "network")
        self.programs = _names_or_all(raw, "programs")
        self.resources = _names_or_all(raw, "resources")
        self.tools = _names_or_all(raw, "tools")
        self.prompts = _names_or_all(raw, "prompts")
        self.events = _names_or_all(raw, "events")
        memory = raw.get("memory_mb")
        if memory is not None and (
            type(memory) is not int or not MIN_MEMORY_MB <= memory <= MAX_MEMORY_MB
        ):
            raise ValueError(
                f"NEEDS: memory_mb must be a number from {MIN_MEMORY_MB} to {MAX_MEMORY_MB}"
            )
        self.memory_mb = memory

    def to_dict(self) -> dict[str, Any]:
        """The parts that are used, in a form that JSON can express."""
        return {key: getattr(self, key) for key in _KEYS if getattr(self, key)}

    def describe(self) -> list[str]:
        """What the plugin may do, for people."""
        lines = []
        if self.read:
            lines.append("read " + ", ".join(self.read))
        if self.write:
            lines.append("change " + ", ".join(self.write))
        if self.network:
            hosts = "" if self.network is True else ": " + ", ".join(self.network)
            lines.append("use the network" + hosts)
        if self.programs:
            programs = "any program" if self.programs is True else ", ".join(self.programs)
            lines.append("run " + programs)
        if self.env:
            lines.append("see " + ", ".join(f"${name}" for name in self.env))
        for key, verb in (("resources", "read"), ("tools", "call"), ("prompts", "fill in")):
            names = getattr(self, key)
            if names:
                shown = "" if names is True else ": " + ", ".join(names)
                lines.append(f"{verb} {key} of this server{shown}")
        if self.events:
            names = "any events" if self.events is True else ", ".join(self.events)
            lines.append("send " + names)
        if self.memory_mb:
            lines.append(f"use {self.memory_mb} MB of memory")
        return lines

    def check_use(self, kind: str, key: str, plugin: str) -> None:
        """Raise :class:`ToolError` if the plugin has not declared that it uses this."""
        if kind not in _USES:
            return  # the language model, which any plugin may ask
        if kind == "event" and key.startswith(plugin.removesuffix(".py") + "."):
            return  # it tells others about itself
        allowed = getattr(self, _USES[kind])
        if allowed is True or any(
            key.startswith(name[:-1]) if name.endswith("*") else key == name
            for name in allowed or ()
        ):
            return
        verb = "send" if kind == "event" else "use"
        raise ToolError(
            f"{plugin} may not {verb} the {kind} {key}. If it should, write this near the top of "
            f'the file: NEEDS = {{"{_USES[kind]}": ["{key}"]}}'
        )

    def resolved(self) -> dict[str, Any]:
        """Like :meth:`to_dict`, with the paths of this device."""
        values = self.to_dict()
        for key in ("read", "write"):
            if key in values:
                values[key] = [found for path in values[key] for found in _find(path)]
        return values


def _paths(raw: dict[str, Any], key: str) -> list[str]:
    paths = _names(raw, key)
    for path in paths:
        if not path.startswith(("/", "~")) and not is_place(path):
            raise ValueError(
                f"NEEDS: {key}: {path!r} must begin with /, with ~ or with a place such as "
                "documents:, downloads:, camera: or shared:"
            )
    return paths


def _find(path: str) -> list[str]:
    try:
        full = os.path.abspath(expand_path(path))
    except NotFound:
        return []  # there is no memory card
    return list(dict.fromkeys([full, *folders_behind(full)]))


def _names(raw: dict[str, Any], key: str) -> list[str]:
    value = raw.get(key) or []
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple, set)) or not all(
        isinstance(name, str) and name for name in value
    ):
        raise ValueError(f"NEEDS: {key} must be a list of texts")
    return sorted(value) if isinstance(value, set) else list(value)


def _names_or_all(raw: dict[str, Any], key: str) -> list[str] | bool:
    value = raw.get(key)
    return value if isinstance(value, bool) else _names(raw, key)
