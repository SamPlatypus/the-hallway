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


class Unavailable(HallwayError):
    """Not possible at the moment, for example because memory is short."""


class ToolError(HallwayError):
    """A problem that the language model should read, in words it understands.

    Raise it in a tool when something is wrong that the model can react to:
    "There is no file named notes.txt. Did you mean note.txt?"
    """


class NotFound(ToolError):
    """What was asked for does not exist.

    Raise it in a resource if there is nothing at the address. A
    ``FileNotFoundError`` that nobody catches counts as the same.
    """


class CannotAsk(ToolError):
    """The app in use lacks something, such as a way to ask the user.

    A tool may catch it and do without. Otherwise the client learns from the
    error which ``capability`` it would have needed.
    """

    def __init__(self, message: str, capability: str) -> None:
        super().__init__(message)
        self.capability = capability


class ControlFlow(BaseException):
    """Ends a handler early, although nothing is wrong.

    Like ``KeyboardInterrupt`` this is not an ``Exception``, so that a tool
    which catches every ``Exception`` does not continue by accident.
    """


class RequestCancelled(ControlFlow):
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


class NoAnswer(RpcError):
    """The client was asked something, but refused or did not reply."""


class InputRequired(ControlFlow):
    """Raised inside a handler when it cannot finish without the client's help.

    ``requests`` maps a key to a request object (``elicitation/create``,
    ``sampling/createMessage`` or ``roots/list``). The core turns this into an
    ``input_required`` result; the client answers and repeats the request.
    """

    def __init__(self, requests: dict[str, dict[str, Any]], state: Any = None) -> None:
        super().__init__("More input is required from the client")
        self.requests = requests
        self.state = state
