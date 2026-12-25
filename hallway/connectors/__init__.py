"""Connectors plug other things into the server.

Another MCP server, a program, a web service in the local network, the phone
itself: each of them becomes tools, resources, prompts and events. They are set
up in the settings under ``connectors``, or in an application with
``app.connectors.plug``.
"""

from __future__ import annotations

TYPE_CHECKING = False
if TYPE_CHECKING:
    from .base import Connector as Connector
    from .manager import Connectors as Connectors

__all__ = ["Connector", "Connectors"]

#: Tells a program which servers have started it, one after the other. Without this,
#: two servers that start each other would do so until the phone gives up.
VIA_VARIABLE = "HALLWAY_VIA"


def __getattr__(name: str) -> object:
    if name == "Connector":
        from .base import Connector

        return Connector
    if name == "Connectors":
        from .manager import Connectors

        return Connectors
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
