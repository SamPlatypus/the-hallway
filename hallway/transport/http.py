"""The Streamable HTTP transport, for web apps and other local programs.

One endpoint serves both protocol eras. A modern request is self-contained.
A legacy client opens a session with ``initialize`` and names it in the
``Mcp-Session-Id`` header from then on.

Every app on a phone can connect to a port on 127.0.0.1, and so can web pages,
through DNS rebinding or a plain cross-site request. The endpoint therefore
demands a bearer token unless told otherwise, checks ``Host`` and ``Origin``,
and only accepts JSON bodies.
"""

from __future__ import annotations

import base64
import binascii
import os
import re
import socket
import time

from .. import log
from ..errors import ConfigError, RpcError, TransportError
from ..protocol import jsonrpc, versions
from . import http1
from .base import Sink, Transport
from .framing import Outbox
from .http1 import HttpError, HttpRequest, RequestParser
from .reactor import Acceptor, Channel, Reactor, Timer, close_channels

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable, Hashable, Iterable
    from typing import Any

    from ..server.connection import Connection
    from ..server.core import Server

    #: Serves everything below an address. Called on the thread of the network,
    #: so it must not wait for anything.
    Route = Callable[["Exchange"], None]

_log = log.get("http")

DEFAULT_PORT = 8765
JSON = "application/json"
SSE = "text/event-stream"

_LOOPBACK_NAMES = frozenset({"localhost", "127.0.0.1", "[::1]"})
_NAME_HEADER_SOURCE = {"tools/call": "name", "prompts/get": "name", "resources/read": "uri"}
_SENTINEL = re.compile(r"=\?base64\?(.*)\?=", re.DOTALL)
_ALLOWED_REQUEST_HEADER = re.compile(
    r"accept|authorization|content-type|last-event-id|(mcp|x-stainless)-[a-z0-9!#$%&'*+.^_`|~-]+",
    re.IGNORECASE,
)

# Statuses for errors found before a handler ran.
_EARLY_STATUS = {
    jsonrpc.PARSE_ERROR: 400,
    jsonrpc.INVALID_REQUEST: 400,
    jsonrpc.INVALID_PARAMS: 400,
    jsonrpc.INTERNAL_ERROR: 503,  # busy or shutting down
}
# Statuses the specification fixes, whoever reports the error.
_FIXED_STATUS = {
    jsonrpc.METHOD_NOT_FOUND: 404,
    jsonrpc.HEADER_MISMATCH: 400,
    jsonrpc.MISSING_CLIENT_CAPABILITY: 400,
    jsonrpc.UNSUPPORTED_PROTOCOL_VERSION: 400,
}


def _same_secret(given: str, expected: str) -> bool:
    try:
        # hmac offers this too, but importing it loads OpenSSL (about 4 MB).
        from _operator import _compare_digest as compare
    except ImportError:
        from hmac import compare_digest as compare
    return bool(compare(given.encode("utf-8", "replace"), expected.encode("utf-8")))


def is_loopback(host: str) -> bool:
    return host in ("localhost", "::1") or re.fullmatch(r"127\.\d+\.\d+\.\d+", host) is not None


def _is_below(path: str, start: str) -> bool:
    return path == start or path.startswith(f"{start}/")


def decode_header_value(value: str) -> str:
    """Undo the ``=?base64?...?=`` encoding of mirrored header values."""
    match = _SENTINEL.fullmatch(value)
    if match is None:
        return value
    try:
        return base64.b64decode(match[1], validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError, ValueError):
        raise RpcError(
            jsonrpc.HEADER_MISMATCH, "Header mismatch: a header is not valid base64"
        ) from None


class HttpTransport(Transport):
    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = DEFAULT_PORT,
        *,
        path: str = "/mcp",
        token: str | None = None,
        allow_anonymous: bool = False,
        allow_remote: bool = False,
        allowed_origins: Iterable[str] = (),
        allowed_hosts: Iterable[str] = (),
        legacy: bool = True,
        max_clients: int = 32,
        max_sessions: int = 16,
        session_idle_seconds: float = 3600.0,
        keepalive_seconds: float = 25.0,
        stream_after_seconds: float = 5.0,
        idle_seconds: float = 75.0,
        request_seconds: float = 60.0,
    ) -> None:
        """
        ``token`` is the bearer token clients must send. Running without one
        needs ``allow_anonymous=True``, because any app on the device could
        then use the server. ``allowed_origins`` lists web origins besides the
        loopback ones, for example ``https://example.org``.
        """
        if token is not None and not re.fullmatch(r"[A-Za-z0-9._~+/=-]{8,}", token):
            raise ConfigError("the token must have at least 8 characters from A-Za-z0-9._~+/=-")
        if token is None and not allow_anonymous:
            raise ConfigError(
                "HTTP needs a token, because every app on the device can reach the port. "
                "Pass token=..., or allow_anonymous=True to accept the risk"
            )
        if not is_loopback(host) and not allow_remote:
            raise ConfigError(
                f"{host} is reachable from other devices. Pass allow_remote=True if you want that"
            )
        if not path.startswith("/"):
            raise ConfigError("the path must start with /")
        self.name = "http"
        self.host = host
        self.port = port
        self.path = path
        self.token = token
        self.allow_remote = allow_remote
        self.allowed_origins = {origin.rstrip("/").lower() for origin in allowed_origins}
        self.allowed_hosts = {name.lower() for name in allowed_hosts}
        self.legacy = legacy
        self.max_clients = max_clients
        self.max_sessions = max_sessions
        self.session_idle_seconds = session_idle_seconds
        self.keepalive_seconds = keepalive_seconds
        self.stream_after_seconds = stream_after_seconds
        self.idle_seconds = idle_seconds
        self.request_seconds = request_seconds
        self.server: Server | None = None
        #: What else can be reached besides MCP: by the beginning of the path.
        self.routes: dict[str, Route] = {}
        #: How large a request to a route may be, if messages of MCP may not be so large.
        self.rooms: dict[str, int] = {}
        self.sessions: dict[str, _Session] = {}
        self._reactor = Reactor()  # replaced by the server's when it starts
        self._acceptor: Acceptor | None = None
        self._clients: set[_HttpClient] = set()

    @property
    def origin(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"http://{host}:{self.port}"

    @property
    def url(self) -> str:
        return self.origin + self.path

    def exchange(self, client: _HttpClient, request: HttpRequest) -> Exchange:
        """Who answers a request: MCP, a route, or nobody."""
        path = request.path.rstrip("/")
        if path == self.path.rstrip("/"):
            return _McpExchange(client, request)
        for start, route in self.routes.items():
            if _is_below(path, start):
                return Exchange(client, request, route)
        return Exchange(client, request, None)

    def room(self, request: HttpRequest) -> int:
        """How large the body of a request may be.

        It arrives before anybody checks who asks. So whoever does not know the
        password cannot fill the memory with more than what is usual.
        """
        assert self.server is not None
        room = self.server.limits.max_message_bytes
        for start, more in self.rooms.items():
            if _is_below(request.path, start) and self.check_token(request):
                room = max(room, more)
        return room

    def endpoint(self) -> dict[str, str]:
        return {"type": "http", "url": self.url}

    # -- life cycle ------------------------------------------------------

    def start(self, server: Server) -> None:
        self.server = server
        family = socket.AF_INET6 if ":" in self.host else socket.AF_INET
        listener = socket.socket(family, socket.SOCK_STREAM)
        try:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind((self.host, self.port))
        except OSError as exc:
            listener.close()
            raise TransportError(f"cannot listen on {self.host}:{self.port}: {exc}") from exc
        listener.listen(32)
        self.port = listener.getsockname()[1]
        self.name = self.url
        self._reactor = server.reactor
        self._reactor.acquire()
        self._acceptor = Acceptor(self._reactor, listener, self._connected)
        if self.token is None:
            _log.warning("%s accepts requests from every app on this device", self.url)
        _log.info("listening on %s", self.url)

    def stop_accepting(self) -> None:
        if self._acceptor is None:
            return
        acceptor, self._acceptor = self._acceptor, None
        acceptor.close()

        def close() -> None:
            for client in list(self._clients):
                client.close_when_idle()

        self._reactor.run_and_wait(close)

    def stop(self) -> None:
        self.stop_accepting()

        def close() -> None:
            for session in list(self.sessions.values()):
                session.close("the server stopped")
            for client in list(self._clients):
                client.finish()

        self._reactor.run_and_wait(close)
        close_channels(self._reactor, lambda: [c.channel for c in list(self._clients)])
        self._reactor.release()

    def _connected(self, sock: socket.socket) -> None:
        if len(self._clients) >= self.max_clients:
            idle = [client for client in self._clients if client.idle]
            if idle:
                min(idle, key=lambda client: client.last_active).channel.close()
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass
        client = _HttpClient(self, sock)
        if len(self._clients) >= self.max_clients:
            client.reply_error(HttpError(503, "too many connections"))
            return
        self._clients.add(client)

    # -- sessions of legacy clients --------------------------------------

    def open_session(self) -> _Session:
        """Create a session, making room by dropping expired or idle ones."""
        now = time.monotonic()
        for session in list(self.sessions.values()):
            if not session.busy and now - session.last_used > self.session_idle_seconds:
                session.close("the session expired")
        while len(self.sessions) >= self.max_sessions:
            idle = [session for session in self.sessions.values() if not session.busy]
            if not idle:
                raise HttpError(503, "too many sessions")
            min(idle, key=lambda session: session.last_used).close("too many sessions")
        session = _Session(self)
        self.sessions[session.id] = session
        return session

    # -- request checks --------------------------------------------------

    def check_access(self, request: HttpRequest) -> None:
        """Raise :class:`HttpError` for requests that must not be served."""
        headers = request.headers
        host = headers.get("host", "").lower()
        name = host if host.endswith("]") else host.rsplit(":", 1)[0] if ":" in host else host
        if not self._host_allowed(host, name):
            raise HttpError(403, "this Host is not allowed")
        origin = headers.get("origin")
        if origin is not None and not self.origin_allowed(origin):
            raise HttpError(403, "this Origin is not allowed")

    def _host_allowed(self, host: str, name: str) -> bool:
        if host in self.allowed_hosts or name in self.allowed_hosts:
            return True
        if name in _LOOPBACK_NAMES or is_loopback(name):
            return True
        # When serving other devices, clients address the server by its IP. A
        # rebinding attack always uses a domain name.
        return self.allow_remote and re.fullmatch(r"[0-9.]+|\[[0-9a-f:.]+\]", name) is not None

    def origin_allowed(self, origin: str) -> bool:
        origin = origin.lower()
        if origin in self.allowed_origins:
            return True
        match = re.fullmatch(r"https?://(\[[0-9a-f:]+\]|[^:/]+)(:\d+)?", origin)
        return match is not None and (match[1] in _LOOPBACK_NAMES or is_loopback(match[1]))

    def check_token(self, request: HttpRequest) -> bool:
        if self.token is None:
            return True
        scheme, _, given = request.headers.get("authorization", "").partition(" ")
        return scheme.lower() == "bearer" and _same_secret(given.strip(), self.token)

    @property
    def principal(self) -> str:
        return "http:token" if self.token is not None else "http:anonymous"


class _Session:
    """A legacy client's session. Lives on the reactor thread."""

    def __init__(self, transport: HttpTransport) -> None:
        from ..server.connection import Connection

        assert transport.server is not None
        self.transport = transport
        # 128 random bits, hex encoded: unguessable and header safe.
        self.id = os.urandom(16).hex()
        self.last_used = time.monotonic()
        self.stream: _McpExchange | None = None
        self.exchanges = 0
        self.connection: Connection = Connection(
            transport.server,
            name=f"http session {self.id[:8]}",
            principal=transport.principal,
            standalone=_SessionSink(self),
        )

    @property
    def busy(self) -> bool:
        return self.stream is not None or self.exchanges > 0

    def close(self, reason: str) -> None:
        self.transport.sessions.pop(self.id, None)
        if self.stream is not None:
            self.stream.end()
        self.connection.close(reason)


class _SessionSink(Sink):
    """Sends messages that belong to no request to the session's GET stream."""

    def __init__(self, session: _Session) -> None:
        self._session = session

    @property
    def can_stream(self) -> bool:  # type: ignore[override]
        return self._session.stream is not None

    def send(self, payload: bytes, kind: str, **options: Any) -> bool:
        stream = self._session.stream
        return stream is not None and stream.send(payload, kind, **options)


class _HttpClient:
    """One TCP connection. Lives on the reactor thread."""

    def __init__(self, transport: HttpTransport, sock: socket.socket) -> None:
        assert transport.server is not None
        self.transport = transport
        self.reactor = transport._reactor
        self.parser = RequestParser(max_body=transport.room)
        self.exchange: Exchange | None = None
        self.last_active = time.monotonic()
        self.closing = False
        self._receiving = False
        self._timer: Timer | None = None
        self.channel = Channel(
            self.reactor, sock, on_data=self._data, on_close=self._gone, on_drain=self._drained
        )
        self._arm(transport.request_seconds)

    @property
    def idle(self) -> bool:
        return self.exchange is None and self.parser.idle

    def _arm(self, seconds: float | None) -> None:
        """Close the connection unless something happens within ``seconds``."""
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        if seconds is not None:
            self._timer = self.reactor.later(seconds, self._timed_out)

    def _timed_out(self) -> None:
        if self.parser.idle:
            self.channel.close()
        else:
            self.reply_error(HttpError(408, "the request took too long to arrive"))

    def _data(self, data: bytes) -> None:
        self.last_active = time.monotonic()
        self.parser.feed(data)
        if self.exchange is not None:
            # The next request has to wait. Do not buffer it without limit.
            if self.parser.buffered > 64 * 1024:
                self.channel.pause()
            return
        self._advance()

    def _advance(self) -> None:
        """Start handling the next request, if it has arrived completely."""
        if self.exchange is not None or self.channel.closed or self.closing:
            return
        try:
            request = self.parser.next()
        except HttpError as exc:
            self.reply_error(exc)
            return
        if request is None:
            if self.parser.expects_continue:
                self.parser.expects_continue = False
                self.channel.write(b"HTTP/1.1 100 Continue\r\n\r\n")
            if self.parser.idle:
                self._arm(self.transport.idle_seconds)
            elif not self._receiving:
                # Counts from the first byte, so that sending very slowly does
                # not keep a connection open forever.
                self._receiving = True
                self._arm(self.transport.request_seconds)
            return
        self._receiving = False
        self._arm(None)
        exchange = self.transport.exchange(self, request)
        self.exchange = exchange
        try:
            exchange.handle()
        except HttpError as exc:
            exchange.reply_error(exc)
        except Exception:
            _log.exception("handling a request failed")
            exchange.reply_error(HttpError(500, "internal error"))

    def exchange_done(self, keep_alive: bool) -> None:
        self.exchange = None
        self.last_active = time.monotonic()
        if self.channel.closed:
            return
        if not keep_alive or self.closing:
            self.channel.finish()
            return
        self.channel.resume()
        # Not a direct call, so that pipelined requests cannot nest deeply.
        self.reactor.call(self._advance)

    def reply_error(self, exc: HttpError) -> None:
        """Answer something that is not even a request, and hang up."""
        body = (exc.detail + "\n").encode("utf-8")
        headers = [
            ("Content-Type", "text/plain; charset=utf-8"),
            ("Content-Length", str(len(body))),
            ("Connection", "close"),
        ]
        self._arm(None)
        self.closing = True
        self.channel.write(http1.head(exc.status, headers) + body)
        self.channel.finish()

    def close_when_idle(self) -> None:
        self.closing = True
        if self.exchange is None:
            self.channel.finish()

    def finish(self) -> None:
        if self.exchange is not None:
            self.exchange.end()
        self.channel.finish()

    def _drained(self) -> None:
        if self.exchange is not None:
            self.exchange.flush()

    def _gone(self) -> None:
        self._arm(None)
        self.transport._clients.discard(self)
        exchange, self.exchange = self.exchange, None
        if exchange is not None:
            exchange.disconnected()


class Exchange(Sink):
    """One HTTP request and its response.

    The transport checks who asks. Then a :data:`Route` answers, now or later:
    with :meth:`reply`, or with an event stream, which begins with the first
    :meth:`write` and ends with :meth:`finish`. These may be called from any
    thread; everything else belongs to the thread of the network.
    """

    #: Which methods there are besides OPTIONS.
    methods = "GET, POST"

    def __init__(self, client: _HttpClient, request: HttpRequest, route: Route | None) -> None:
        self.client = client
        self.transport = client.transport
        self.reactor = client.reactor
        self.request = request
        self.streaming = False
        self.done = False
        #: Called once when nobody waits for the response any more, whether it
        #: was complete or not.
        self.on_close: Callable[[], object] | None = None
        self._route = route
        self._outbox = Outbox(wake=self._wake)
        self._final: tuple[int, str | None, bytes | None] | None = None
        self._scheduled = False
        self._timer: Timer | None = None
        self._extra_headers: list[tuple[str, str]] = []
        self._last_write = 0.0

    @property
    def server(self) -> Server:
        assert self.transport.server is not None
        return self.transport.server

    # -- checking the request --------------------------------------------

    def handle(self) -> None:
        request, transport = self.request, self.transport
        if request.path == "/healthz" and request.method in ("GET", "HEAD"):
            transport.check_access(request)
            self._respond(200, "text/plain; charset=utf-8", b"ok\n")
            return
        serve = self._serving()
        transport.check_access(request)
        origin = request.headers.get("origin")
        if origin is not None:
            self._extra_headers = [
                ("Access-Control-Allow-Origin", origin),
                ("Access-Control-Expose-Headers", "Mcp-Session-Id, WWW-Authenticate"),
                ("Vary", "Origin"),
            ]
        if request.method == "OPTIONS":
            self._preflight()
            return
        if not transport.check_token(request):
            self._extra_headers.append(("WWW-Authenticate", 'Bearer realm="hallway"'))
            raise HttpError(401, "a valid bearer token is required")
        serve()

    def _serving(self) -> Callable[[], None]:
        """What answers the request once it was checked."""
        route = self._route
        if route is None:
            raise HttpError(404, "there is nothing at this path")
        return lambda: route(self)

    def _preflight(self) -> None:
        """Answer a browser that asks whether a cross-origin request is allowed."""
        wanted = self.request.headers.get("access-control-request-headers", "")
        names = [name.strip() for name in wanted.split(",") if name.strip()]
        allowed = [name for name in names if _ALLOWED_REQUEST_HEADER.fullmatch(name)]
        self._extra_headers += [
            ("Access-Control-Allow-Methods", f"{self.methods}, OPTIONS"),
            ("Access-Control-Allow-Headers", ", ".join(allowed) or "Content-Type"),
            ("Access-Control-Max-Age", "600"),
        ]
        if self.request.headers.get("access-control-request-private-network") == "true":
            self._extra_headers.append(("Access-Control-Allow-Private-Network", "true"))
        self._respond(204)

    def check_json(self) -> None:
        """Refuse a body of another type.

        A page from another site can only send other types without asking first.
        Insisting on JSON therefore keeps such pages out.
        """
        media_type = self.request.headers.get("content-type", "").split(";")[0].strip().lower()
        if media_type != JSON:
            raise HttpError(415, "the Content-Type must be application/json")

    def add_header(self, name: str, value: str) -> None:
        """Add a header to the response, before it is sent."""
        self._extra_headers.append((name, value))

    # -- answering, from any thread --------------------------------------

    def reply(self, status: int, body: bytes, content_type: str = JSON) -> None:
        """Send a complete response."""
        self._final = (status, content_type, body)
        self._wake()

    def write(self, data: bytes, *, key: Hashable | None = None, droppable: bool = False) -> bool:
        """Send a part of an event stream. False if nobody reads it any more.

        See :class:`~hallway.transport.framing.Outbox` for ``key`` and
        ``droppable``.
        """
        return not self.done and self._outbox.put(data, key=key, droppable=droppable)

    def finish(self) -> None:
        """End an event stream, or the request without any response."""
        self._final = (204, None, None)
        self._wake()

    def _wake(self) -> None:
        if not self._scheduled:
            self._scheduled = True
            self.reactor.call(self.flush)

    # -- writing the response --------------------------------------------

    def _frame(self, payload: bytes) -> bytes:
        """What a queued message looks like in an event stream."""
        return payload

    def flush(self) -> None:
        """Move queued messages to the socket, as far as the client keeps up."""
        self._scheduled = False
        if self.done:
            return
        final = self._final
        if final is None and self.client.channel.backlog > Channel.HIGH_WATER:
            return  # called again when the backlog has shrunk
        waiting = self._outbox.take()
        if waiting:
            if not self.streaming:
                self.start_stream()
            self._write_stream(b"".join(self._frame(payload) for payload in waiting))
        if final is None:
            return
        status, content_type, payload = final
        if self.streaming:
            if payload is not None:
                self._write_stream(self._frame(payload))
            self.end()
        else:
            self._respond(status, content_type, payload or b"")

    def start_stream(self) -> None:
        """Begin an event stream. Belongs to the thread of the network."""
        self.streaming = True
        if self._timer is not None:
            self._timer.cancel()
        headers = [
            ("Content-Type", SSE),
            ("Cache-Control", "no-cache, no-transform"),
            ("X-Accel-Buffering", "no"),
        ]
        if self._chunked:
            headers.append(("Transfer-Encoding", "chunked"))
        headers.append(("Connection", "keep-alive" if self._keep_alive else "close"))
        self.client.channel.write(http1.head(200, headers + self._extra_headers))
        # Lets the client see that the stream is open before anything happens.
        self._write_stream(http1.SSE_COMMENT)
        self._schedule_keepalive()

    @property
    def _chunked(self) -> bool:
        return self.request.version >= (1, 1)

    @property
    def _keep_alive(self) -> bool:
        return self.request.keep_alive and self._chunked and not self.client.closing

    def _write_stream(self, data: bytes) -> None:
        self._last_write = time.monotonic()
        self.client.channel.write(http1.chunk(data) if self._chunked else data)

    def _schedule_keepalive(self) -> None:
        interval = self.transport.keepalive_seconds
        if interval > 0:
            self._timer = self.reactor.later(interval, self._keepalive)

    def _keepalive(self) -> None:
        if self.done:
            return
        if time.monotonic() - self._last_write >= self.transport.keepalive_seconds * 0.5:
            self._write_stream(http1.SSE_COMMENT)
        self._schedule_keepalive()

    def _respond(self, status: int, content_type: str | None = None, body: bytes = b"") -> None:
        """Send a complete response that is not a stream."""
        if self.done:
            return
        headers = []
        if content_type is not None:
            headers.append(("Content-Type", content_type))
        if status != 204:
            headers.append(("Content-Length", str(len(body))))
        if status == 503:
            headers.append(("Retry-After", "1"))
        if status == 405:
            headers.append(("Allow", self.methods))
        headers.append(("Cache-Control", "no-store"))
        keep_alive = self.request.keep_alive and not self.client.closing
        headers.append(("Connection", "keep-alive" if keep_alive else "close"))
        data = http1.head(status, headers + self._extra_headers)
        if self.request.method != "HEAD":
            data += body
        self.client.channel.write(data)
        self._finished(keep_alive)

    def reply_error(self, exc: HttpError) -> None:
        """Refuse the request."""
        if self.streaming:
            self.end()
        else:
            self._respond(exc.status, JSON, self._describe(exc))

    def _describe(self, exc: HttpError) -> bytes:
        return jsonrpc.encode({"error": {"message": exc.detail}})

    # -- the end ---------------------------------------------------------

    def end(self) -> None:
        """Finish a stream."""
        if self.done:
            return
        if self.streaming and self._chunked:
            self.client.channel.write(http1.LAST_CHUNK)
        self._finished(self.streaming and self._keep_alive)

    def _finished(self, keep_alive: bool) -> None:
        self._release()
        self.client.exchange_done(keep_alive)

    def disconnected(self) -> None:
        """The client hung up before the response was complete."""
        if not self.done:
            self._release()

    def _release(self) -> None:
        self.done = True
        self._outbox.close()
        if self._timer is not None:
            self._timer.cancel()
        close, self.on_close = self.on_close, None
        if close is not None:
            close()


class _McpExchange(Exchange):
    """A request to the endpoint of MCP, and its response.

    The response starts undecided. If the final message is the first one to be
    sent, it becomes a plain JSON body. If a notification comes first, or the
    result takes several seconds, it becomes an event stream.
    """

    shared = False

    def __init__(self, client: _HttpClient, request: HttpRequest) -> None:
        super().__init__(client, request, None)
        self.can_stream = request.accepts(SSE)
        self.modern = False
        self.session: _Session | None = None
        self.connection: Connection | None = None

    @property
    def methods(self) -> str:  # type: ignore[override]
        return "POST, GET, DELETE" if self.transport.legacy else "POST"

    # -- routing ---------------------------------------------------------

    def _serving(self) -> Callable[[], None]:
        return self._serve

    def _serve(self) -> None:
        request, transport = self.request, self.transport
        if request.method == "POST":
            self._post()
        elif request.method == "GET" and transport.legacy:
            self._open_session_stream()
        elif request.method == "DELETE" and transport.legacy:
            self._require_session().close("the client ended the session")
            self._respond(204)
        else:
            raise HttpError(405, "use POST")

    def _post(self) -> None:
        request = self.request
        self.check_json()
        if not request.accepts(JSON) and not request.accepts(SSE):
            raise HttpError(406, "the client must accept application/json and text/event-stream")
        try:
            message = jsonrpc.decode(request.body)
        except RpcError as exc:
            self._reply_rpc_error(None, exc)
            return
        if isinstance(message, list):
            self._legacy_message(message)
            return
        try:
            kind = jsonrpc.classify(message)
        except RpcError as exc:
            self._reply_rpc_error(jsonrpc.readable_id(message), exc)
            return
        if kind == jsonrpc.REQUEST and self._is_modern(message):
            self._modern_request(message)
        elif self._names_modern_version():
            # Notifications carry no metadata, so only the header tells.
            if kind == jsonrpc.RESPONSE:
                raise HttpError(400, "this protocol version has no client responses")
            self._respond(202)
        else:
            self._legacy_message(message)

    def _names_modern_version(self) -> bool:
        return self.request.headers.get("mcp-protocol-version") in versions.MODERN_VERSIONS

    def _is_modern(self, message: dict[str, Any]) -> bool:
        if versions.looks_modern(message.get("params")) or not self.transport.legacy:
            return True
        headers = self.request.headers
        version = headers.get("mcp-protocol-version")
        if version in versions.SUPPORTED_VERSIONS:
            return version in versions.MODERN_VERSIONS
        if message["method"] == "initialize":
            return False
        # Only modern clients send Mcp-Method, and an unknown version is more
        # likely to be newer than older.
        return version is not None or "mcp-method" in headers

    def _modern_request(self, message: dict[str, Any]) -> None:
        from ..server.connection import Connection

        assert self.transport.server is not None
        self.modern = True
        meta = versions.raw_meta(message.get("params"))
        required = (versions.META_PROTOCOL_VERSION, versions.META_CLIENT_CAPABILITIES)
        if all(key in meta for key in required):
            # Checked before the version itself: a client that contradicts
            # itself should hear about that first.
            try:
                check_mirrored_headers(self.request, message, self.transport.server)
            except RpcError as exc:
                self._reply_rpc_error(message["id"], exc)
                return
        self.connection = Connection(
            self.transport.server,
            name="http",
            principal=self.transport.principal,
            allow_legacy=self.transport.legacy,
            stateless=True,
        )
        self._watch_duration()
        self.connection.handle_request(message, self)

    def _legacy_message(self, message: Any) -> None:
        assert self.transport.server is not None
        if not self.transport.legacy:
            exc = RpcError(jsonrpc.INVALID_REQUEST, "Invalid Request: batches are not supported")
            self._reply_rpc_error(None, exc)
            return
        version = self.request.headers.get("mcp-protocol-version", versions.HTTP_DEFAULT_VERSION)
        if version not in versions.LEGACY_VERSIONS:
            raise HttpError(400, f"unsupported protocol version {version}")
        is_object = isinstance(message, dict)
        if is_object and message.get("method") == "initialize" and "id" in message:
            session = self.transport.open_session()
            self._extra_headers.append(("Mcp-Session-Id", session.id))
        else:
            session = self._require_session()
        self.session = session
        self.connection = session.connection
        if is_object and jsonrpc.classify(message) != jsonrpc.REQUEST:
            session.connection.handle(message, self)
            self._respond(202)
            return
        if isinstance(message, list) and not any(_is_request(item) for item in message):
            session.connection.handle(message, _Discard())
            self._respond(202)
            return
        session.exchanges += 1
        self._watch_duration()
        session.connection.handle(message, self)

    def _require_session(self) -> _Session:
        session_id = self.request.headers.get("mcp-session-id")
        if session_id is None:
            raise HttpError(
                400,
                "the Mcp-Session-Id header is missing; start a session with initialize, or send "
                f"{versions.META_PROTOCOL_VERSION} in _meta",
            )
        session = self.transport.sessions.get(session_id)
        if session is None:
            raise HttpError(404, "this session does not exist or has expired")
        session.last_used = time.monotonic()
        return session

    def _open_session_stream(self) -> None:
        """A legacy client opens the stream for messages unrelated to requests."""
        if "mcp-session-id" not in self.request.headers:
            raise HttpError(405, "use POST")
        if not self.can_stream:
            raise HttpError(406, "the client must accept text/event-stream")
        session = self._require_session()
        if session.stream is not None:
            # Most likely a leftover of a connection that broke silently.
            session.stream.end()
        self.session = session
        session.stream = self
        self.start_stream()

    # -- sending, from any thread ----------------------------------------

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
        if self.done:
            return False
        if kind == jsonrpc.RESPONSE:
            self.reply(self._status(error_code, early), payload)
            return True
        return self.can_stream and self.write(payload, key=key, droppable=droppable)

    def abandon(self) -> None:
        # The client cancelled. It no longer reads this response, but HTTP still
        # wants one.
        self.finish()

    # -- writing the response --------------------------------------------

    def _frame(self, payload: bytes) -> bytes:
        return http1.sse_event(payload)

    def _status(self, error_code: int | None, early: bool) -> int:
        if error_code is None:
            return 200
        if not self.modern:
            # To a legacy client 404 would mean that its session is gone.
            return 400 if early and error_code == jsonrpc.PARSE_ERROR else 200
        if error_code in _FIXED_STATUS:
            return _FIXED_STATUS[error_code]
        return _EARLY_STATUS.get(error_code, 200) if early else 200

    def _watch_duration(self) -> None:
        """Turn slow responses into streams, which can be kept alive."""
        if self.can_stream:
            self._timer = self.reactor.later(self.transport.stream_after_seconds, self._slow)

    def _slow(self) -> None:
        if not self.done and not self.streaming:
            self.start_stream()

    def _reply_rpc_error(self, request_id: str | int | None, exc: RpcError) -> None:
        payload = jsonrpc.encode(jsonrpc.error(request_id, exc))
        status = _FIXED_STATUS.get(exc.code) or _EARLY_STATUS.get(exc.code, 400)
        self._respond(status, JSON, payload)

    def _describe(self, exc: HttpError) -> bytes:
        """A JSON-RPC error without an id."""
        rpc = RpcError(jsonrpc.INVALID_REQUEST, exc.detail)
        return jsonrpc.encode(jsonrpc.error(None, rpc))

    # -- the end ---------------------------------------------------------

    def _finished(self, keep_alive: bool) -> None:
        self._close_connection("the request is finished")
        super()._finished(keep_alive)

    def disconnected(self) -> None:
        # For a modern client this is how a request is cancelled. A legacy client
        # would send notifications/cancelled, so there the request goes on,
        # although nobody will see its result.
        if not self.done:
            super().disconnected()
            self._close_connection("the client disconnected")

    def _close_connection(self, reason: str) -> None:
        if self.connection is not None and self.session is None:
            self.connection.close(reason)

    def _release(self) -> None:
        super()._release()
        session = self.session
        if session is not None:
            if session.stream is self:
                session.stream = None
            elif session.exchanges and self.request.method == "POST":
                session.exchanges -= 1


class _Discard(Sink):
    def send(self, payload: bytes, kind: str, **_: object) -> bool:
        return False


def _is_request(item: Any) -> bool:
    try:
        return jsonrpc.classify(item) == jsonrpc.REQUEST
    except RpcError:
        return True  # it deserves an error response


def check_mirrored_headers(request: HttpRequest, message: dict[str, Any], server: Server) -> None:
    """Compare the headers that repeat parts of the body with the body.

    Programs between client and server may act on the headers alone, so a
    request in which the two disagree must be refused.
    """

    def mismatch(text: str) -> RpcError:
        return RpcError(jsonrpc.HEADER_MISMATCH, f"Header mismatch: {text}")

    headers = request.headers
    for name in ("mcp-protocol-version", "mcp-method", "mcp-name"):
        if name in request.repeated:
            raise mismatch(f"{name} occurs more than once")
    params = message["params"]
    method = message["method"]
    version = headers.get("mcp-protocol-version")
    if version is None:
        raise mismatch("the MCP-Protocol-Version header is missing")
    if version != params["_meta"][versions.META_PROTOCOL_VERSION]:
        raise mismatch("MCP-Protocol-Version does not match the request body")
    if "mcp-method" not in headers:
        raise mismatch("the Mcp-Method header is missing")
    if headers["mcp-method"] != method:
        raise mismatch("Mcp-Method does not match the request body")
    source = _NAME_HEADER_SOURCE.get(method)
    if source is None:
        return
    value = params.get(source)
    if isinstance(value, str):
        if "mcp-name" not in headers:
            raise mismatch("the Mcp-Name header is missing")
        if decode_header_value(headers["mcp-name"]) != value:
            raise mismatch("Mcp-Name does not match the request body")
    if method == "tools/call" and server.param_headers is not None and isinstance(value, str):
        _check_param_headers(headers, params, server.param_headers(value), mismatch)


def _check_param_headers(
    headers: dict[str, str],
    params: dict[str, Any],
    expected: dict[str, tuple[str, ...]],
    mismatch: Any,
) -> None:
    for name, path in expected.items():
        value: Any = params.get("arguments")
        for step in path:
            value = value.get(step) if isinstance(value, dict) else None
        header = headers.get(f"mcp-param-{name.lower()}")
        label = f"Mcp-Param-{name}"
        if value is None:
            if header is not None:
                raise mismatch(f"{label} is present, but the request body has no such value")
            continue
        if header is None:
            raise mismatch(f"the {label} header is missing")
        if not _same_value(decode_header_value(header), value):
            raise mismatch(f"{label} does not match the request body")


def _same_value(text: str, value: Any) -> bool:
    if isinstance(value, bool):
        return text == ("true" if value else "false")
    if isinstance(value, (int, float)):
        try:
            return float(text) == float(value)
        except (ValueError, OverflowError):
            return False
    return bool(text == value)
