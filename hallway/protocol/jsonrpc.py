"""JSON-RPC 2.0: decoding, checking and encoding messages.

This module is pure. It performs no I/O, knows no MCP methods and keeps no
state, so it can be tested exhaustively and reused by clients and servers.
"""

from __future__ import annotations

import json

from ..errors import RpcError

TYPE_CHECKING = False
if TYPE_CHECKING:
    from typing import Any, TypeGuard

    #: JSON-RPC allows more, but MCP restricts ids to strings and integers.
    RequestId = str | int

# Standard JSON-RPC codes.
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603

# Codes the MCP specification defines (2026-07-28).
HEADER_MISMATCH = -32020
MISSING_CLIENT_CAPABILITY = -32021
UNSUPPORTED_PROTOCOL_VERSION = -32022
MCP_CODES = (HEADER_MISMATCH, MISSING_CLIENT_CAPABILITY, UNSUPPORTED_PROTOCOL_VERSION)

# Only sent to clients that negotiated 2025-11-25 or earlier.
LEGACY_RESOURCE_NOT_FOUND = -32002

#: Answers a request that came when the server was about to stop. Nothing has
#: been done for it, so a client can send it to the next server.
NOT_BEGUN = "The server is shutting down"

REQUEST = "request"
NOTIFICATION = "notification"
RESPONSE = "response"

#: Deeper messages are refused. Real MCP messages stay far below this.
MAX_DEPTH = 100


def _reject_constant(name: str) -> Any:
    raise ValueError(f"{name} is not valid JSON")


def _parse_float(text: str) -> float:
    value = float(text)
    if value in (_INFINITY, -_INFINITY):
        raise ValueError(f"number out of range: {text[:32]}")
    return value


_INFINITY = float("inf")
_decoder = json.JSONDecoder(parse_constant=_reject_constant, parse_float=_parse_float)
_encoder = json.JSONEncoder(ensure_ascii=False, separators=(",", ":"), allow_nan=False)
_ascii_encoder = json.JSONEncoder(ensure_ascii=True, separators=(",", ":"), allow_nan=False)

# Legal inside JSON strings, but some clients split their input with functions
# that treat these as line ends. Escaping them costs nothing and avoids that.
_UNICODE_LINE_ENDS = {0x0085: "\\u0085", 0x2028: "\\u2028", 0x2029: "\\u2029"}


def decode(data: bytes | bytearray | memoryview | str, *, max_depth: int = MAX_DEPTH) -> Any:
    """Parse one JSON text. Raises :class:`RpcError` (-32700) if that fails."""
    if isinstance(data, str):
        text = data
    else:
        data = bytes(data)
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            raise RpcError(PARSE_ERROR, "Parse error: message is not valid UTF-8") from None
    try:
        value = _decoder.decode(text)
    except RecursionError:
        raise RpcError(PARSE_ERROR, "Parse error: message is nested too deeply") from None
    except ValueError as exc:
        raise RpcError(PARSE_ERROR, f"Parse error: {exc}") from None
    # Counting brackets is a fast C loop. Only a message with more brackets
    # than the limit can be too deep, so nearly every message skips the walk.
    if text.count("[") + text.count("{") > max_depth and _deeper_than(value, max_depth):
        raise RpcError(PARSE_ERROR, "Parse error: message is nested too deeply")
    return value


def _deeper_than(value: Any, limit: int) -> bool:
    stack = [(value, 1)]
    while stack:
        node, depth = stack.pop()
        if isinstance(node, dict):
            children = node.values()
        elif isinstance(node, list):
            children = node  # type: ignore[assignment]
        else:
            continue
        if depth > limit:
            return True
        for child in children:
            if isinstance(child, (dict, list)):
                stack.append((child, depth + 1))
    return False


def encode(message: Any) -> bytes:
    """Serialise a message to UTF-8 JSON that contains no line breaks.

    Raises ``TypeError`` or ``ValueError`` for values JSON cannot represent.
    """
    text = _encoder.encode(message)
    if "\u2028" in text or "\u2029" in text or "\u0085" in text:
        text = text.translate(_UNICODE_LINE_ENDS)
    try:
        return text.encode("utf-8")
    except UnicodeEncodeError:
        # Lone surrogates, e.g. from a file name that is not valid UTF-8.
        return _ascii_encoder.encode(message).encode("ascii")


def is_request_id(value: Any) -> TypeGuard[RequestId]:
    return isinstance(value, str) or (isinstance(value, int) and not isinstance(value, bool))


def readable_id(message: Any) -> RequestId | None:
    """The id of a possibly malformed message, if it has a usable one."""
    if isinstance(message, dict):
        value = message.get("id")
        if is_request_id(value):
            return value
    return None


def id_key(value: RequestId) -> tuple[bool, RequestId]:
    """A dictionary key that keeps ``1`` and ``"1"`` apart."""
    return (isinstance(value, str), value)


def classify(message: Any) -> str:
    """Return the kind of a decoded message, or raise -32600 if it is not one."""
    if not isinstance(message, dict):
        raise RpcError(INVALID_REQUEST, "Invalid Request: a message must be a JSON object")
    if message.get("jsonrpc") != "2.0":
        raise RpcError(INVALID_REQUEST, 'Invalid Request: "jsonrpc" must be "2.0"')
    if "method" in message:
        method = message["method"]
        if not isinstance(method, str) or not method:
            raise RpcError(INVALID_REQUEST, 'Invalid Request: "method" must be a non-empty string')
        if "id" not in message:
            return NOTIFICATION
        if not is_request_id(message["id"]):
            raise RpcError(INVALID_REQUEST, 'Invalid Request: "id" must be a string or an integer')
        return REQUEST
    if "result" in message or "error" in message:
        if "result" in message and "error" in message:
            raise RpcError(INVALID_REQUEST, "Invalid Request: a response has a result or an error")
        if "error" in message and not isinstance(message["error"], dict):
            raise RpcError(INVALID_REQUEST, 'Invalid Request: "error" must be an object')
        return RESPONSE
    raise RpcError(INVALID_REQUEST, "Invalid Request: neither a request nor a response")


def params_of(message: dict[str, Any]) -> dict[str, Any]:
    """The ``params`` of a request or notification. Missing and null mean empty."""
    params = message.get("params")
    if params is None:
        return {}
    if not isinstance(params, dict):
        raise RpcError(INVALID_PARAMS, 'Invalid params: "params" must be an object')
    return params


def request(request_id: RequestId, method: str, params: Any = None) -> dict[str, Any]:
    message: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id, "method": method}
    if params is not None:
        message["params"] = params
    return message


def notification(method: str, params: Any = None) -> dict[str, Any]:
    message: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
    if params is not None:
        message["params"] = params
    return message


def result(request_id: RequestId, value: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "result": value}


def error(request_id: RequestId | None, exc: RpcError) -> dict[str, Any]:
    """An error response. The id is left out when it could not be read."""
    message: dict[str, Any] = {"jsonrpc": "2.0"}
    if request_id is not None:
        message["id"] = request_id
    message["error"] = exc.to_object()
    return message
