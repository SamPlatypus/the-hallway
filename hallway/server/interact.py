"""Asking the client for input while one of its requests is being handled.

The modern protocol has no server-to-client requests. A server that needs a
value answers with ``input_required``; the client collects the answers and
sends the original request again. Nothing is remembered in between: answers
from earlier rounds travel in ``requestState``, which is signed because it
passes through the client's hands.

Legacy clients are asked with an ordinary JSON-RPC request in the other
direction. Handlers use one call, :func:`ask`, for both.

Many clients cannot ask their user anything. On a phone there is still another
way to the same person, see :class:`Owner`.
"""

from __future__ import annotations

import json
import os
import time

from ..errors import InputRequired, RpcError
from ..protocol import jsonrpc

TYPE_CHECKING = False
if TYPE_CHECKING:
    from typing import Any, Protocol

    from .cancel import CancelToken
    from .context import RequestContext

    class Owner(Protocol):
        """Whoever has the phone in the hand, such as :mod:`hallway.device.owner`."""

        def is_present(self) -> bool: ...

        def answer(
            self, params: dict[str, Any], who: str, cancel: CancelToken | None = None
        ) -> dict[str, Any]: ...


#: The requests a server may embed, and the capability each one needs.
CAPABILITY_FOR = {
    "elicitation/create": "elicitation",
    "sampling/createMessage": "sampling",
    "roots/list": "roots",
}

#: The only methods whose result may be ``input_required``.
MAY_ASK = frozenset({"tools/call", "prompts/get", "resources/read"})

_MAX_STATE_CHARS = 256 * 1024
_FORMAT = "h1"


def ask(ctx: RequestContext, requests: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Return the client's answer to each request, by key."""
    if not requests:
        return {}
    if ctx.modern:
        answers = known_answers(ctx)
        missing = {key: req for key, req in requests.items() if key not in answers}
        answers.update(_ask_owner(ctx, missing))
        missing = {key: req for key, req in missing.items() if key not in answers}
        if missing:
            raise InputRequired(missing)
        return {key: answers[key] for key in requests}
    for request in requests.values():
        _require_support(ctx, request)
    collected = _ask_owner(ctx, requests)
    for key, request in requests.items():
        if key in collected:
            continue
        params = request.get("params")
        if params is not None and params.get("mode") == "url":
            # Only the protocol of 2025-11-25 has this field, and demands it.
            params = {**params, "elicitationId": os.urandom(8).hex()}
        ctx.clock.pause()
        try:
            collected[key] = ctx.connection.request(
                request["method"], params, sink=ctx.sink, cancel=ctx.cancel
            )
        finally:
            ctx.clock.resume()
    return collected


def _ask_owner(ctx: RequestContext, requests: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Let the owner of the phone answer what the client cannot ask."""
    owner = ctx.server.owner
    mine = [
        request
        for request in requests.items()
        if request[1]["method"] == "elicitation/create"
        and not ctx.client_supports("elicitation", _mode_of(request[1]))
    ]
    if owner is None or not mine or not owner.is_present():
        return {}
    for request in requests.values():
        _require_support(ctx, request)  # so that nobody answers in vain
    who = str(ctx.params.get("name") or ctx.params.get("uri") or "")
    ctx.pulse("The phone shows a question")
    found = {}
    for key, request in mine:
        ctx.clock.pause()
        try:
            # If the client has to repeat the request, this is not asked again.
            found[key] = ctx.answers[key] = owner.answer(
                request.get("params") or {}, who, ctx.cancel
            )
        finally:
            ctx.clock.resume()
    return found


def can_ask(ctx: RequestContext, capability: str, mode: str | None = None) -> bool:
    """Whether somebody can answer: the client, or for a question, the owner of the phone."""
    if ctx.client_supports(capability, mode):
        return True
    owner = ctx.server.owner
    return capability == "elicitation" and owner is not None and owner.is_present()


def _mode_of(request: dict[str, Any]) -> str:
    return str((request.get("params") or {}).get("mode", "form"))


def known_answers(ctx: RequestContext) -> dict[str, dict[str, Any]]:
    """Answers from this request and, through its state, from earlier rounds."""
    responses = ctx.params.get("inputResponses")
    if responses is not None and not isinstance(responses, dict):
        raise RpcError(jsonrpc.INVALID_PARAMS, 'Invalid params: "inputResponses" must be an object')
    answers: dict[str, dict[str, Any]] = dict(open_state(ctx).get("answers", {}))
    for key, response in (responses or {}).items():
        if not isinstance(response, dict):
            raise RpcError(
                jsonrpc.INVALID_PARAMS, f"Invalid params: input response {key!r} must be an object"
            )
        answers[key] = response
    answers.update(ctx.answers)
    return answers


def open_state(ctx: RequestContext) -> dict[str, Any]:
    """The verified content of ``requestState``, or ``{}`` if there is none."""
    token = ctx.params.get("requestState")
    if token is None:
        return {}
    state = _verify(ctx, token)
    if state is None:
        raise RpcError(
            jsonrpc.INVALID_PARAMS,
            "Invalid params: requestState is invalid or has expired; send the request again "
            "without it",
        )
    return state


def user_state(ctx: RequestContext) -> Any:
    """What the handler stored with ``InputRequired(state=...)`` last time."""
    return open_state(ctx).get("user")


def input_required(ctx: RequestContext, need: InputRequired) -> dict[str, Any]:
    """Turn a raised :class:`InputRequired` into a result."""
    if ctx.method not in MAY_ASK or not ctx.modern:
        raise RpcError(jsonrpc.INTERNAL_ERROR, f"Internal error: {ctx.method} cannot ask for input")
    for request in need.requests.values():
        _require_support(ctx, request)
    state: dict[str, Any] = {"answers": known_answers(ctx)}
    if need.state is not None:
        state["user"] = need.state
    result: dict[str, Any] = {"resultType": "input_required"}
    if need.requests:
        result["inputRequests"] = need.requests
    result["requestState"] = _seal(ctx, state)
    return result


def _require_support(ctx: RequestContext, request: dict[str, Any]) -> None:
    method = request["method"]
    capability = CAPABILITY_FOR.get(method)
    if capability is None:
        raise RpcError(jsonrpc.INTERNAL_ERROR, f"Internal error: {method} is not an input request")
    mode = _mode_of(request) if capability == "elicitation" else None
    if can_ask(ctx, capability, mode):
        return
    message = f"The client does not support {capability}, which this request needs"
    raise missing_capability(ctx, message, capability, {mode: {}} if mode == "url" else {})


def missing_capability(
    ctx: RequestContext, message: str, capability: str, details: dict[str, Any] | None = None
) -> RpcError:
    """The error for a request that needs what the client cannot do."""
    if not ctx.modern:
        return RpcError(jsonrpc.INVALID_REQUEST, message)
    required = {"requiredCapabilities": {capability: details or {}}}
    return RpcError(jsonrpc.MISSING_CLIENT_CAPABILITY, message, required)


# -- signed state --------------------------------------------------------


def _binding(ctx: RequestContext) -> str:
    """Ties state to the client and to the request it was issued for."""
    relevant = {
        key: value
        for key, value in ctx.params.items()
        if key not in ("_meta", "inputResponses", "requestState")
    }
    return json.dumps([ctx.principal, ctx.method, relevant], sort_keys=True)


def _mac(ctx: RequestContext, body: str) -> str:
    # Imported here: hashlib loads OpenSSL, about 4 MB that most servers on a
    # phone never need.
    import hashlib

    text = f"{_FORMAT}\n{body}\n{_binding(ctx)}"
    return hashlib.blake2b(
        text.encode("utf-8", "surrogatepass"), key=ctx.server.secret(), digest_size=32
    ).hexdigest()


def _seal(ctx: RequestContext, state: dict[str, Any]) -> str:
    import base64

    state = {**state, "expires": int(time.time() + ctx.server.limits.input_ttl)}
    body = base64.urlsafe_b64encode(jsonrpc.encode(state)).decode("ascii").rstrip("=")
    token = f"{_FORMAT}.{body}.{_mac(ctx, body)}"
    if len(token) > _MAX_STATE_CHARS:
        raise RpcError(
            jsonrpc.INTERNAL_ERROR, "Internal error: the answers so far are too long to go on"
        )
    return token


def _verify(ctx: RequestContext, token: Any) -> dict[str, Any] | None:
    if not isinstance(token, str) or len(token) > _MAX_STATE_CHARS:
        return None
    parts = token.split(".")
    if len(parts) != 3 or parts[0] != _FORMAT or not token.isascii():
        return None
    import base64
    import hmac

    if not hmac.compare_digest(parts[2], _mac(ctx, parts[1])):
        return None
    try:
        padded = parts[1] + "=" * (-len(parts[1]) % 4)
        state = jsonrpc.decode(base64.urlsafe_b64decode(padded))
    except (ValueError, RpcError):
        return None
    if not isinstance(state, dict) or state.get("expires", 0) < time.time():
        return None
    return state
