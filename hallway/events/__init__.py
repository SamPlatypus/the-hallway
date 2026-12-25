"""Things that happen, and who wants to know about them.

An event is a name such as ``lamp.on`` with some facts. Plugins, apps and
scripts send them, and whoever has asked for it hears about them: a function
marked with ``@on``, another program, a client. The programs need not run at the
same time, because a file remembers what has happened. See ``docs/07-integration.md``.
"""

from __future__ import annotations

TYPE_CHECKING = False
if TYPE_CHECKING:
    from .bus import EventBus as EventBus
    from .event import Event as Event
    from .handler import Handler as Handler, on as on
    from .journal import EventLog as EventLog

_EXPORTS = {
    "Event": "event",
    "EventBus": "bus",
    "EventLog": "journal",
    "Handler": "handler",
    "on": "handler",
}

__all__ = ["Event", "EventBus", "EventLog", "Handler", "on"]


def __getattr__(name: str) -> object:
    module = _EXPORTS.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from importlib import import_module

    return getattr(import_module(f"{__name__}.{module}"), name)
