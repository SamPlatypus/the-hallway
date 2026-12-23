"""The methods that list definitions: ``tools/list`` and its siblings."""

from __future__ import annotations

from . import definitions

TYPE_CHECKING = False
if TYPE_CHECKING:
    from typing import Any

    from ..server.context import RequestContext
    from ..server.core import Handler, Server
    from .registry import Registry

PAGE_SIZE = 100
#: How long clients may rely on a list without asking again. They hear about
#: changes earlier if they subscribe.
FRESH_MS = 60_000


def install(server: Server, registry: Registry, kind: str) -> None:
    """Register the list method for one kind of definition."""
    names = definitions.KINDS[kind]
    server.method(names.method, _lister(registry, kind))
    server.hub.offer(names.group)


def _lister(registry: Registry, kind: str) -> Handler:
    field = definitions.KINDS[kind].field

    def handler(ctx: RequestContext, params: dict[str, Any]) -> dict[str, Any]:
        registry.refresh()
        entries, following = registry.page(kind, params.get("cursor"), PAGE_SIZE)
        value: dict[str, Any] = {
            field: [
                definitions.render(kind, entry.definition, ctx.protocol_version)
                for entry in entries
            ],
            "ttlMs": FRESH_MS,
            "cacheScope": "private",
        }
        if following is not None:
            value["nextCursor"] = following
        return value

    return handler
