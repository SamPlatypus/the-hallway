"""Exceptions used throughout Hallway."""

from __future__ import annotations

TYPE_CHECKING = False
if TYPE_CHECKING:
    from typing import Any


class HallwayError(Exception):
    """Base class of every error Hallway raises on purpose."""


class ConfigError(HallwayError, ValueError):
    """A setting is missing, contradictory or unsafe."""


class LifecycleError(HallwayError, RuntimeError):
    """An operation is not allowed in the server's current state."""


class TransportError(HallwayError):
    """A connection could not be opened, or broke."""


class RequestCancelled(HallwayError):
    """The client cancelled the request that is being handled."""


class RpcError(HallwayError):
    """An error that is sent to the other side as a JSON-RPC error object.

    Raise it for *protocol* problems, such as an unknown tool name. Problems
    that a language model could react to (a file is missing, a value is out of
    range) belong in a tool result with ``isError`` set instead.
    """

    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data

    def to_object(self) -> dict[str, Any]:
        error: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.data is not None:
            error["data"] = self.data
        return error


class InputRequired(HallwayError):
    """Raised inside a handler when it cannot finish without the client's help.

    ``requests`` maps a key to a request object (``elicitation/create``,
    ``sampling/createMessage`` or ``roots/list``). The core turns this into an
    ``input_required`` result; the client answers and repeats the request.
    """

    def __init__(self, requests: dict[str, dict[str, Any]], state: Any = None) -> None:
        super().__init__("More input is required from the client")
        self.requests = requests
        self.state = state
