"""One client channel: a stdio process, a socket, or an HTTP session.

A connection turns incoming messages into requests, keeps track of those that
are still running so they can be cancelled, and holds the session state that
only legacy protocol versions have.
"""

from __future__ import annotations

import itertools
import os
import threading

from .. import log
from ..errors import NoAnswer, RequestCancelled, RpcError
from ..protocol import jsonrpc, versions
from ..transport.base import NullSink, Sink
from .context import RequestContext

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable, Hashable
    from typing import Any

    from .cancel import CancelToken
    from .core import Server

_log = log.get("connection")


class LegacySession:
    """What a legacy client agreed on in its ``initialize`` handshake."""

    __slots__ = (
        "client_capabilities",
        "client_info",
        "initialized",
        "log_level",
        "subscriptions",
        "version",
    )

    def __init__(
        self, version: str, client_capabilities: dict[str, Any], client_info: dict[str, Any]
    ) -> None:
        self.version = version
        self.client_capabilities = client_capabilities
        self.client_info = client_info
        self.initialized = False
        # Until the client chooses a level the server may decide what to send.
        self.log_level: str | None = "info"
        self.subscriptions: set[str] = set()


class _Reply:
    """A response we are waiting for."""

    __slots__ = ("cancelled", "event", "message")

    def __init__(self) -> None:
        self.event = threading.Event()
        self.message: dict[str, Any] | None = None
        self.cancelled = False

    def deliver(self, message: dict[str, Any] | None) -> None:
        self.message = message
        self.event.set()

    def cancel(self) -> None:
        self.cancelled = True
        self.event.set()


class Connection:
    def __init__(
        self,
        server: Server,
        *,
        name: str,
        principal: str = "local",
        standalone: Sink | None = None,
        allow_legacy: bool = True,
        stateless: bool = False,
    ) -> None:
        self.server = server
        self.name = name
        #: Who is on the other end, as established by the transport.
        self.principal = principal
        #: Where messages go that belong to no request (legacy only).
        self.standalone: Sink = standalone or NullSink()
        #: Whether this endpoint also serves legacy clients.
        self.allow_legacy = allow_legacy
        #: True for a single modern HTTP request, which cannot start a session.
        self.stateless = stateless
        self.legacy: LegacySession | None = None
        self.closed = False
        #: Called when it is closed, whoever did that.
        self.on_close: Callable[[], object] | None = None
        self._lock = threading.Lock()
        self._active: dict[Hashable, RequestContext] = {}
        self._replies: dict[Hashable, _Reply] = {}
        self._ids = itertools.count(1)
        self._own_name = ""
        server.connection_opened(self)

    # -- incoming messages -----------------------------------------------

    def receive(self, data: bytes, sink: Sink) -> None:
        """Handle one undecoded message from a stream transport."""
        try:
            message = jsonrpc.decode(data)
        except RpcError as exc:
            self.refuse(None, exc, sink)
            return
        self.handle(message, sink)

    def handle(self, message: Any, sink: Sink) -> None:
        if isinstance(message, list):
            self._handle_batch(message, sink)
            return
        try:
            kind = jsonrpc.classify(message)
        except RpcError as exc:
            self.refuse(jsonrpc.readable_id(message), exc, sink)
            return
        if kind == jsonrpc.REQUEST:
            self.handle_request(message, sink)
        elif kind == jsonrpc.NOTIFICATION:
            self.handle_notification(message)
        else:
            self.handle_response(message)

    def refuse(self, request_id: str | int | None, exc: RpcError, sink: Sink) -> None:
        """Answer a message that never became a request."""
        payload = jsonrpc.encode(jsonrpc.error(request_id, exc))
        sink.send(payload, jsonrpc.RESPONSE, error_code=exc.code, early=True)

    def handle_request(self, message: dict[str, Any], sink: Sink) -> None:
        try:
            ctx = self._admit(message, sink)
        except RpcError as exc:
            self.refuse(message["id"], exc, sink)
            return
        self.server.dispatch(ctx)

    def handle_notification(self, message: dict[str, Any]) -> None:
        method = message["method"]
        try:
            params = jsonrpc.params_of(message)
        except RpcError as exc:
            _log.debug("ignored a malformed %s: %s", method, exc)
            return
        if method == "notifications/cancelled":
            request_id = params.get("requestId")
            if jsonrpc.is_request_id(request_id):
                reason = params.get("reason")
                self.cancel(request_id, reason if isinstance(reason, str) else None)
        elif method == "notifications/initialized":
            if self.legacy is not None and not self.legacy.initialized:
                self.legacy.initialized = True
                self.server.hub.add_legacy(self)
        else:
            # Unknown notifications must be ignored, not answered.
            _log.debug("ignored notification %s", method)

    def handle_response(self, message: dict[str, Any]) -> None:
        """The answer to a request that this server sent to a legacy client."""
        request_id = message.get("id")
        reply = None
        if jsonrpc.is_request_id(request_id):
            with self._lock:
                reply = self._replies.pop(jsonrpc.id_key(request_id), None)
        if reply is None:
            _log.debug("ignored a response to an unknown request")
        else:
            reply.deliver(message)

    def _handle_batch(self, messages: list[Any], sink: Sink) -> None:
        # Only 2025-03-26 has batches; before and after they are invalid.
        if self.legacy is None or self.legacy.version != versions.BATCH_VERSION:
            exc = RpcError(jsonrpc.INVALID_REQUEST, "Invalid Request: batches are not supported")
            self.refuse(None, exc, sink)
            return
        if not messages:
            exc = RpcError(jsonrpc.INVALID_REQUEST, "Invalid Request: the batch is empty")
            self.refuse(None, exc, sink)
            return
        expected = 0
        for message in messages:
            try:
                expected += jsonrpc.classify(message) == jsonrpc.REQUEST
            except RpcError:
                expected += 1
        batch = BatchSink(sink, expected)
        for message in messages:
            if isinstance(message, dict) and message.get("method") == "initialize":
                exc = RpcError(jsonrpc.INVALID_REQUEST, "initialize must not be part of a batch")
                self.refuse(jsonrpc.readable_id(message), exc, batch)
            elif isinstance(message, list):
                exc = RpcError(jsonrpc.INVALID_REQUEST, "Invalid Request: nested batch")
                self.refuse(None, exc, batch)
            else:
                self.handle(message, batch)

    # -- admission -------------------------------------------------------

    def _admit(self, message: dict[str, Any], sink: Sink) -> RequestContext:
        """Check a request and work out by which protocol era to serve it."""
        method = message["method"]
        params = jsonrpc.params_of(message)
        session = self.legacy
        if versions.looks_modern(params) or self.stateless or not self.allow_legacy:
            era = versions.MODERN
            meta = versions.parse_modern_meta(params)
        elif session is not None or method in ("initialize", "ping"):
            era = versions.LEGACY
            raw, progress_token = versions.parse_legacy_meta(params)
            meta = versions.RequestMeta(
                session.version if session else versions.LATEST_LEGACY,
                session.client_capabilities if session else {},
                session.client_info if session else None,
                progress_token=progress_token,
                raw=raw,
            )
        else:
            # Neither era: report what the modern protocol is missing.
            era = versions.MODERN
            meta = versions.parse_modern_meta(params)
        spec = self.server.methods.get(method)
        if spec is None or era not in spec.eras:
            raise RpcError(jsonrpc.METHOD_NOT_FOUND, f"Method not found: {method}")
        ctx = RequestContext(self.server, self, sink, message["id"], method, params, era, meta)
        key = jsonrpc.id_key(ctx.id)
        with self._lock:
            if self.closed:
                raise RpcError(jsonrpc.INTERNAL_ERROR, "The connection is closed")
            if key in self._active:
                raise RpcError(
                    jsonrpc.INVALID_REQUEST, "Invalid Request: this id is already in use"
                )
            if len(self._active) >= self.server.limits.max_in_flight:
                raise busy()
            self._active[key] = ctx
        return ctx

    def forget(self, ctx: RequestContext) -> None:
        with self._lock:
            key = jsonrpc.id_key(ctx.id)
            if self._active.get(key) is ctx:
                del self._active[key]

    # -- cancellation ----------------------------------------------------

    def cancel(self, request_id: str | int, reason: str | None = None) -> bool:
        """The client no longer wants the result of a request."""
        with self._lock:
            ctx = self._active.get(jsonrpc.id_key(request_id))
        if ctx is None or ctx.method == "initialize":
            return False
        _log.debug("cancelled %s: %s", ctx.method, reason or "no reason given")
        # From here on nothing more is sent for this request, even if its
        # handler needs a moment to stop.
        ctx.abandon()
        ctx.cancel.cancel(reason or "the client cancelled the request")
        return True

    def close(self, reason: str = "the client disconnected") -> None:
        """The channel is gone: cancel everything that depends on it."""
        with self._lock:
            if self.closed:
                return
            self.closed = True
            active = list(self._active.values())
            replies = list(self._replies.values())
            self._replies.clear()
        for ctx in active:
            ctx.abandon()
            ctx.cancel.cancel(reason)
        for reply in replies:
            reply.cancel()
        self.server.hub.remove_legacy(self)
        self.server.connection_closed(self)
        if self.on_close is not None:
            self.on_close()

    # -- requests to a legacy client -------------------------------------

    def request(
        self,
        method: str,
        params: dict[str, Any] | None,
        *,
        sink: Sink | None = None,
        cancel: CancelToken | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """Ask the client for something and wait for the answer."""
        # A client may still answer a question of the server before this one, so
        # the same number must not mean something else now.
        self._own_name = self._own_name or f"hallway-{os.urandom(4).hex()}"
        request_id = f"{self._own_name}-{next(self._ids)}"
        key = jsonrpc.id_key(request_id)
        reply = _Reply()
        with self._lock:
            if self.closed:
                raise RequestCancelled("the connection is closed")
            self._replies[key] = reply
        target = sink if sink is not None and sink.can_stream else self.standalone
        remove = cancel.on_cancel(reply.cancel) if cancel is not None else None
        limit = timeout if timeout is not None else self.server.limits.client_reply_seconds
        try:
            payload = jsonrpc.encode(jsonrpc.request(request_id, method, params))
            if not target.send(payload, jsonrpc.REQUEST):
                raise NoAnswer(jsonrpc.INTERNAL_ERROR, "The client has no open stream to ask on")
            answered = reply.event.wait(limit)
        finally:
            if remove is not None:
                remove()
            with self._lock:
                self._replies.pop(key, None)
        if reply.message is None:
            notice = {"requestId": request_id, "reason": "no longer needed"}
            target.send(
                jsonrpc.encode(jsonrpc.notification("notifications/cancelled", notice)),
                jsonrpc.NOTIFICATION,
            )
            if reply.cancelled:
                raise RequestCancelled("cancelled while waiting for the client")
            assert not answered
            raise NoAnswer(
                jsonrpc.INTERNAL_ERROR, f"The client did not answer {method} in {limit:g} s"
            )
        if "error" in reply.message:
            problem = reply.message["error"]
            text = problem.get("message") if isinstance(problem, dict) else None
            raise NoAnswer(jsonrpc.INTERNAL_ERROR, f"The client refused {method}: {text or '?'}")
        value = reply.message.get("result")
        return value if isinstance(value, dict) else {}


def busy() -> RpcError:
    return RpcError(
        jsonrpc.INTERNAL_ERROR,
        "The server is busy; try again in a moment",
        {"reason": "busy", "retryAfterMs": 500},
    )


class BatchSink(Sink):
    """Collects the responses to a JSON-RPC batch into one array."""

    def __init__(self, target: Sink, expected: int) -> None:
        self._target = target
        self._missing = expected
        self._parts: list[bytes] = []
        self._lock = threading.Lock()
        self.shared = target.shared
        self.can_stream = target.can_stream

    def send(self, payload: bytes, kind: str, **options: Any) -> bool:
        if kind != jsonrpc.RESPONSE:
            return self._target.send(payload, kind, **options)
        with self._lock:
            self._parts.append(payload)
        self._one_less()
        return True

    def abandon(self) -> None:
        self._one_less()

    def _one_less(self) -> None:
        with self._lock:
            self._missing -= 1
            if self._missing:
                return
            parts = self._parts
        if parts:
            self._target.send(b"[" + b",".join(parts) + b"]", jsonrpc.RESPONSE)
        else:
            self._target.abandon()
