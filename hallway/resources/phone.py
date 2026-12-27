"""The phone itself as resources: ``device://battery`` and others.

What says something about a person is only offered if it was asked for by name:
the clipboard, the location, contacts, messages and so on.
"""

from __future__ import annotations

import time

from ..device import facts, termux
from ..errors import ConfigError
from .files import size_text
from .resource import Resource

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable, Iterable
    from typing import Any

    from ..tools.tool import Tool

#: What everybody may know.
STATUS: dict[str, tuple[str, Callable[[], Any], float]] = {
    "battery": ("The charge of the battery, and whether it is charging", facts.battery, 60),
    "memory": ("How much memory is available, in bytes", facts.memory, 5),
    "storage": ("How much storage is free, in bytes", facts.storage, 60),
    "system": ("The model of the phone and its system", facts.system, 3600),
}


def _json(name: str, *arguments: str, seconds: float = 5.0) -> Callable[[], Any]:
    return lambda: termux.ask(name, *arguments, seconds=seconds)


#: What is private. Every one of these needs a permission of the app Termux:API.
PRIVATE: dict[str, tuple[str, Callable[[], Any], float]] = {
    "clipboard": ("The text in the clipboard", lambda: termux.call("termux-clipboard-get"), 0),
    "location": (
        "Where the phone is, from the network",
        _json("termux-location", "-p", "network", seconds=25),
        60,
    ),
    "wifi": ("The wireless network in use", _json("termux-wifi-connectioninfo"), 10),
    "contacts": ("Names and numbers of all contacts", _json("termux-contact-list"), 300),
    "notifications": ("The notifications on the screen", _json("termux-notification-list"), 5),
    "messages": ("The last text messages", _json("termux-sms-list", "-l", "20"), 30),
    "calls": ("The last telephone calls", _json("termux-call-log", "-l", "20"), 30),
}


class SharedPhone:
    """What clients may know about the phone. ``private`` are keys of ``PRIVATE``."""

    name = "phone"

    def __init__(self, private: Iterable[str] = ()) -> None:
        self.private = list(private)
        unknown = [name for name in self.private if name not in PRIVATE]
        if unknown:
            raise ConfigError(
                f"the phone cannot share {unknown[0]!r}; possible are {', '.join(PRIVATE)}"
            )

    def resources(self) -> list[Resource]:
        offered = {**STATUS, **{name: PRIVATE[name] for name in self.private}}
        return [_Fact(name, *details) for name, details in offered.items()]

    def tools(self) -> list[Tool]:
        from ..tools.tool import FunctionTool

        return [FunctionTool(phone_status, read_only=True, open_world=False)]


class _Fact(Resource):
    """One of the things that a phone knows."""

    abstract = True

    def __init__(self, name: str, description: str, ask: Callable[[], Any], fresh: float) -> None:
        self.uri = f"device://{name}"
        self.name = name
        self.description = description
        self.fresh = fresh
        self.has_tool = name in STATUS
        self.mime_type = "text/plain" if name == "clipboard" else "application/json"
        self._ask = ask
        super().__init__()

    def read(self) -> object:
        return self._ask()


def _duration(seconds: float) -> str:
    """Only as exact as people would say it."""
    for size, unit in ((86400, "days"), (3600, "hours")):
        if seconds >= 2 * size:
            return f"{seconds / size:.0f} {unit}"
    return f"{seconds / 60:.0f} minutes"


def phone_status() -> str:
    """Tells the charge of the battery, free memory and storage, and the model of the phone."""
    lines = [f"Time: {time.strftime('%A %Y-%m-%d %H:%M')}"]
    battery = facts.battery()
    if battery:
        # If this were left out, some models would say that it is charging.
        details = ["charging" if battery.get("charging") else "not charging"]
        if battery.get("status") == "full":
            details = ["full"]
        if "temperature" in battery:
            details.append(f"{battery['temperature']:.0f} °C")
        lines.append(f"Battery: {battery['percent']} % ({', '.join(details)})")
    else:
        lines.append("Battery: unknown")
    memory = facts.memory()
    if memory:
        # What is free comes first, because small models read "2 GB of 8 GB available"
        # as 8 GB, and "2 GB available (8 GB in all)" sometimes as well.
        available, total = memory.get("available", 0), memory.get("total", 0)
        lines.append(f"Free memory: {size_text(available)} (of {size_text(total)})")
    names = {"own": "Free storage", "shared": "Free shared storage", "card": "Free on the card"}
    seen = set()
    for name, sizes in facts.storage().items():
        text = f"{size_text(sizes['free'])} (of {size_text(sizes['total'])})"
        if text not in seen:  # usually both are on the same device
            lines.append(f"{names[name]}: {text}")
        seen.add(text)
    system = facts.system()
    model = " ".join(str(system[key]) for key in ("maker", "model") if key in system)
    version = f"{system['system']} {system.get('version', '')}".strip()
    lines.append(f"System: {', '.join(filter(None, [model, version]))}")
    if "running_seconds" in system:
        lines.append(f"Running for: {_duration(system['running_seconds'])}")
    return "\n".join(lines)
