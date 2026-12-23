"""What the server core expects from a transport."""

from __future__ import annotations

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Hashable

    from ..server.core import Server


class Sink:
    """Where the messages that belong to one request are sent.

    On a stream (stdio, a Unix socket) every request shares one sink. Over HTTP
    each POST has its own, which decides between a JSON body and an SSE stream.

    No method may block: handlers call them while holding locks.
    """

    #: True if messages of several requests are interleaved on one channel.
    shared = False
    #: False if only the final response can be delivered.
    can_stream = True

    def send(
        self,
        payload: bytes,
        kind: str,
        *,
        error_code: int | None = None,
        early: bool = False,
        key: Hashable | None = None,
        droppable: bool = False,
    ) -> bool:
        """Queue one encoded message.

        ``kind`` is ``"response"``, ``"notification"`` or ``"request"``. For an
        error response ``error_code`` holds its code, and ``early`` tells that
        the request was refused before a handler ran. See
        :class:`~hallway.transport.framing.Outbox` for ``key`` and ``droppable``.
        """
        raise NotImplementedError

    def abandon(self) -> None:
        """The request was cancelled: there will be no response."""


class NullSink(Sink):
    """Drops everything, for sessions that have no open stream right now."""

    can_stream = False

    def send(self, payload: bytes, kind: str, **_: object) -> bool:
        return False


class Transport:
    """Accepts clients and passes their messages to the server."""

    name = "transport"

    def endpoint(self) -> dict[str, str] | None:
        """How other processes can connect, once started. None if they cannot."""
        return None

    def start(self, server: Server) -> None:
        """Begin accepting messages. Called once per server start."""
        raise NotImplementedError

    def stop_accepting(self) -> None:
        """Take no new clients. Requests already being handled go on."""

    def stop(self) -> None:
        """Flush what is queued, then close every connection."""
