"""MCP protocol versions and the metadata that travels with each request.

MCP has two *eras*. In the **modern** era (2026-07-28 and later) the protocol
is stateless: every request states its version and the client's capabilities.
In the **legacy** era (2025-11-25 and earlier) a client opens a session with an
``initialize`` handshake first. Hallway serves both at the same time, because
llama.cpp, the usual client on a phone, still speaks 2024-11-05.
"""

from __future__ import annotations

from ..errors import RpcError
from . import jsonrpc

TYPE_CHECKING = False
if TYPE_CHECKING:
    from typing import Any

MODERN = "modern"
LEGACY = "legacy"

#: Newest first.
MODERN_VERSIONS = ("2026-07-28",)
LEGACY_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
SUPPORTED_VERSIONS = MODERN_VERSIONS + LEGACY_VERSIONS
LATEST_MODERN = MODERN_VERSIONS[0]
LATEST_LEGACY = LEGACY_VERSIONS[0]

#: The only version in which a message may be a JSON-RPC batch.
BATCH_VERSION = "2025-03-26"
#: Assumed for HTTP requests that carry neither a version header nor a session.
HTTP_DEFAULT_VERSION = "2025-03-26"

META_PREFIX = "io.modelcontextprotocol/"
META_PROTOCOL_VERSION = META_PREFIX + "protocolVersion"
META_CLIENT_CAPABILITIES = META_PREFIX + "clientCapabilities"
META_CLIENT_INFO = META_PREFIX + "clientInfo"
META_LOG_LEVEL = META_PREFIX + "logLevel"
META_SERVER_INFO = META_PREFIX + "serverInfo"
META_SUBSCRIPTION_ID = META_PREFIX + "subscriptionId"
#: Not a part of the protocol: how many characters of text the client has room for.
META_MAX_TEXT = "hallway/max_text"
#: Neither is this: identifies a server, so that servers that offer each other's
#: tools can tell when something is their own.
META_ID = "hallway/id"
#: The servers through which something was passed on.
META_VIA = "hallway/via"
#: Marks a tool that is only there for clients that do not know resources.
META_BRIDGE = "hallway/bridge"
#: Says that a tool asks the user itself before it does anything.
META_ASKS = "hallway/asks"

#: Syslog severities, as used by ``notifications/message``.
LOG_LEVELS = {
    "debug": 0,
    "info": 1,
    "notice": 2,
    "warning": 3,
    "error": 4,
    "critical": 5,
    "alert": 6,
    "emergency": 7,
}


def at_least(version: str, minimum: str) -> bool:
    """True if ``version`` is a known version and not older than ``minimum``."""
    if version not in SUPPORTED_VERSIONS:
        return False
    return SUPPORTED_VERSIONS.index(version) <= SUPPORTED_VERSIONS.index(minimum)


def negotiate_legacy(requested: Any) -> str:
    """The version an ``initialize`` request is answered with."""
    if isinstance(requested, str) and requested in LEGACY_VERSIONS:
        return requested
    return LATEST_LEGACY


def raw_meta(params: Any) -> dict[str, Any]:
    if isinstance(params, dict):
        meta = params.get("_meta")
        if isinstance(meta, dict):
            return meta
    return {}


def looks_modern(params: Any) -> bool:
    """Whether a request opted into the modern era by naming its version."""
    return META_PROTOCOL_VERSION in raw_meta(params)


class RequestMeta:
    """The checked ``_meta`` of one request."""

    __slots__ = (
        "client_capabilities",
        "client_info",
        "log_level",
        "progress_token",
        "protocol_version",
        "raw",
    )

    def __init__(
        self,
        protocol_version: str,
        client_capabilities: dict[str, Any],
        client_info: dict[str, Any] | None = None,
        log_level: str | None = None,
        progress_token: str | int | None = None,
        raw: dict[str, Any] | None = None,
    ) -> None:
        self.protocol_version = protocol_version
        self.client_capabilities = client_capabilities
        self.client_info = client_info
        self.log_level = log_level
        self.progress_token = progress_token
        self.raw = raw or {}


def _progress_token(meta: dict[str, Any]) -> str | int | None:
    token = meta.get("progressToken")
    if token is None:
        return None
    if not jsonrpc.is_request_id(token):
        raise RpcError(
            jsonrpc.INVALID_PARAMS,
            'Invalid params: "progressToken" must be a string or an integer',
        )
    return token


def parse_modern_meta(params: dict[str, Any]) -> RequestMeta:
    """Check the metadata every modern request must carry.

    A missing or malformed field is -32602, an unknown version -32022.
    """
    meta = params.get("_meta")
    if not isinstance(meta, dict):
        raise RpcError(
            jsonrpc.INVALID_PARAMS,
            f"Invalid params: _meta must contain {META_PROTOCOL_VERSION} "
            f"and {META_CLIENT_CAPABILITIES}",
        )
    missing = [k for k in (META_PROTOCOL_VERSION, META_CLIENT_CAPABILITIES) if k not in meta]
    if missing:
        raise RpcError(
            jsonrpc.INVALID_PARAMS, f"Invalid params: _meta is missing {' and '.join(missing)}"
        )
    version = meta[META_PROTOCOL_VERSION]
    if not isinstance(version, str):
        raise RpcError(
            jsonrpc.INVALID_PARAMS, f"Invalid params: {META_PROTOCOL_VERSION} must be a string"
        )
    if version not in MODERN_VERSIONS:
        raise unsupported_version(version)
    capabilities = meta[META_CLIENT_CAPABILITIES]
    if not isinstance(capabilities, dict):
        raise RpcError(
            jsonrpc.INVALID_PARAMS, f"Invalid params: {META_CLIENT_CAPABILITIES} must be an object"
        )
    client_info = meta.get(META_CLIENT_INFO)
    if client_info is not None and not isinstance(client_info, dict):
        raise RpcError(
            jsonrpc.INVALID_PARAMS, f"Invalid params: {META_CLIENT_INFO} must be an object"
        )
    log_level = meta.get(META_LOG_LEVEL)
    if log_level is not None and (not isinstance(log_level, str) or log_level not in LOG_LEVELS):
        raise RpcError(
            jsonrpc.INVALID_PARAMS,
            f"Invalid params: {META_LOG_LEVEL} must be one of {', '.join(LOG_LEVELS)}",
        )
    return RequestMeta(version, capabilities, client_info, log_level, _progress_token(meta), meta)


def parse_legacy_meta(params: dict[str, Any]) -> tuple[dict[str, Any], str | int | None]:
    """The raw ``_meta`` and progress token of a legacy request."""
    meta = params.get("_meta")
    if meta is None:
        return {}, None
    if not isinstance(meta, dict):
        raise RpcError(jsonrpc.INVALID_PARAMS, "Invalid params: _meta must be an object")
    return meta, _progress_token(meta)


def unsupported_version(requested: str) -> RpcError:
    return RpcError(
        jsonrpc.UNSUPPORTED_PROTOCOL_VERSION,
        "Unsupported protocol version",
        {"supported": list(SUPPORTED_VERSIONS), "requested": requested},
    )
