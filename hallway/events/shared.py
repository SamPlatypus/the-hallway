"""What has happened, as resources for clients: ``events://recent``.

A client that has subscribed to one of these addresses is told when there is
something new.
"""

from __future__ import annotations

from ..errors import NotFound
from ..resources.resource import FunctionResource
from .event import check_pattern, matches
from .journal import KEPT_EVENTS

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable, Iterable
    from typing import Any

    from ..resources.resource import Resource
    from .bus import EventBus
    from .event import Event

ADDRESS = "events://recent"
#: How many events a client gets.
_SHOWN = 50


class SharedEvents:
    """Lets clients see the events that match one of the ``patterns``."""

    def __init__(self, bus: EventBus, patterns: Iterable[str] = ("*",)) -> None:
        self._bus = bus
        self.patterns = tuple(check_pattern(pattern) for pattern in patterns)
        self._remove: Callable[[], None] | None = None

    def resources(self) -> list[Resource]:
        def recent() -> object:
            return self._recent("*")

        def recent_of(name: str) -> object:
            return self._recent(name)

        shown = "" if "*" in self.patterns else f": {', '.join(self.patterns)}"
        return [
            FunctionResource(
                ADDRESS,
                recent,
                name="recent events",
                description=f"What has happened lately on this phone{shown}",
                mime_type="application/json",
            ),
            FunctionResource(
                ADDRESS + "/{name}",
                recent_of,
                name="recent events of one kind",
                description="What has happened lately. The name may contain a *, such as lamp.*",
                mime_type="application/json",
            ),
        ]

    def begin(self) -> None:
        """Tell clients from now on that something has happened."""
        if self._remove is None:
            self._remove = self._bus.listen(self._tell, *self.patterns)

    def end(self) -> None:
        if self._remove is not None:
            self._remove()
            self._remove = None

    def _recent(self, name: str) -> list[dict[str, Any]]:
        check_pattern(name)
        if "*" not in name and not matches(self.patterns, name):
            raise NotFound(f"The events {name} are not shared.")
        # Two patterns have to match, which the file cannot find out.
        events = self._bus.log.recent(*self.patterns, limit=KEPT_EVENTS)
        found = [event.to_dict() for event in events if matches((name,), event.name)]
        return found[-_SHOWN:]

    def _tell(self, event: Event) -> None:
        server = self._bus.registry.server
        if server is None:
            return
        for uri in server.hub.watched_uris():
            before, address, name = uri.partition(ADDRESS)
            if address and not before and matches((name.lstrip("/") or "*",), event.name):
                server.hub.resource_updated(uri)
