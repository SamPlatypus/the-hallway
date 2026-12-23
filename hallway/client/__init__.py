"""A small synchronous MCP client for stdio, Unix sockets, HTTP and in-process use."""

from __future__ import annotations

TYPE_CHECKING = False
if TYPE_CHECKING:
    from .client import Client as Client, ClientError as ClientError, Subscription as Subscription

__all__ = ["Client", "ClientError", "Subscription"]


def __getattr__(name: str) -> object:
    if name in __all__:
        from . import client

        return getattr(client, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
