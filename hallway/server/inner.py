"""Using one thing that a server offers from inside another.

A prompt reads resources and calls tools, and a tool may do the same. All of it
happens on behalf of the request that the client has sent: it ends when that is
cancelled, and questions go to the same user.

Whatever is harmless stays harmless. A client may fetch a prompt just to show
it, so a prompt cannot use a tool that changes something, not even through
another tool.
"""

from __future__ import annotations

from ..errors import CannotAsk, RpcError, ToolError
from . import interact
from .context import RequestContext

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable
    from typing import Any

    #: Gets the request, a name or an address, and arguments.
    Offer = Callable[[Any, str, dict[str, Any]], dict[str, Any]]

#: What can be used, and the result that belongs to it in the protocol.
RESOURCE = "resource"  # ReadResourceResult
TOOL = "tool"  # CallToolResult
PROMPT = "prompt"  # GetPromptResult
MODEL = "model"  # CreateMessageResult
EVENT = "event"  # {"id": ...}

#: The method by which the event bus calls handlers. No client can use it.
HANDLE_EVENT = "hallway/event"

#: How many things may use each other in a row. Each may need a process.
MAX_DEPTH = 3
#: How much one request of a client may use altogether.
MAX_USES = 200


class InnerRequest(RequestContext):
    """The request of a client, as seen by what is used while handling it."""

    __slots__ = ("_outer", "by", "depth", "harmless", "number")

    def __init__(self, outer: RequestContext, *, harmless: bool, by: str = "") -> None:
        for name in RequestContext.__slots__:
            setattr(self, name, getattr(outer, name))
        #: Only what the client has asked for reports its progress.
        self.progress_token = None
        self._outer = outer
        #: Who wants to use something: the name of a plugin or of the application.
        self.by = by
        self.depth = 1
        #: Whether nothing may be changed.
        self.harmless = harmless
        if isinstance(outer, InnerRequest):
            self.depth += outer.depth
            self.harmless |= outer.harmless
        # The list belongs to all that is done for the request of the client.
        self.uses[0] += 1
        self.number = self.uses[0]

    @property
    def finished(self) -> bool:
        return self._outer.finished

    def notify(self, method: str, params: dict[str, Any], **options: Any) -> bool:
        return self._outer.notify(method, params, **options)

    def pulse(self, message: str) -> bool:
        return self._outer.pulse(message)

    def ask_client(self, requests: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
        # Everybody counts their questions from one, but the client sees them all.
        names = {key: f"{self.number}.{key}" for key in requests}
        answers = self._outer.ask_client({names[key]: requests[key] for key in requests})
        return {key: answers[name] for key, name in names.items()}


def use(
    request: RequestContext,
    kind: str,
    key: str,
    arguments: dict[str, Any],
    *,
    harmless: bool = False,
    by: str = "",
) -> dict[str, Any]:
    """Use something on behalf of a client. Returns the result as JSON.

    ``harmless`` says that whoever wants to use it must not change anything, and
    ``by`` is their name. Raises :class:`ToolError` if it is impossible or fails.
    """
    request.cancel.raise_if_cancelled()
    offer = request.server.offers.get(kind)
    if kind == MODEL:
        return _generate(request, offer, key, arguments)
    if offer is None:
        raise ToolError(f"This server offers no {kind}s.")
    inner = InnerRequest(request, harmless=harmless, by=by)
    if inner.depth > MAX_DEPTH:
        raise ToolError(f"{key} cannot be used, because too many others already use each other.")
    if inner.number > MAX_USES:
        raise ToolError(f"This uses more than {MAX_USES} tools, resources and prompts.")
    try:
        return offer(inner, key, arguments)
    except RpcError as exc:
        raise ToolError(exc.message) from None


def _generate(
    request: RequestContext, offer: Offer | None, key: str, params: dict[str, Any]
) -> dict[str, Any]:
    """Let the server's own language model answer the question named ``key``.

    The same question in an earlier round of the request has the same answer. A
    new one would lead to other questions for the user, and so on without end.
    """
    if offer is None:
        raise CannotAsk("This needs a language model, but there is none.", "sampling")
    answer = recall(request, key)
    if answer is None:
        request.clock.pause()
        try:
            answer = offer(request, key, params)
        finally:
            request.clock.resume()
        remember(request, key, answer)
    return answer


def remember(request: RequestContext, key: str, value: dict[str, Any]) -> None:
    """Keep something for the case that the client has to repeat the request.

    It travels through the hands of the client, so it cannot be a secret.
    """
    request.answers[_full_key(request, key)] = value


def recall(request: RequestContext, key: str) -> dict[str, Any] | None:
    """What :func:`remember` has kept, now or in an earlier round of the request."""
    key = _full_key(request, key)
    found = request.answers.get(key)
    if found is None and request.modern:
        found = interact.known_answers(request).get(key)
    return found


def _full_key(request: RequestContext, key: str) -> str:
    return f"{request.number}.{key}" if isinstance(request, InnerRequest) else key
