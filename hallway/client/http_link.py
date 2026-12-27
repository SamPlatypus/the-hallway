"""The client's end of the Streamable HTTP transport."""

from __future__ import annotations

import base64
import contextlib
import http.client
import re
import socket
import threading
import time
import urllib.parse

from .. import log
from ..errors import RpcError, TransportError
from ..protocol import jsonrpc, versions
from .links import MAX_MESSAGE_BYTES, Link, said_by_system, transport_failure

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping
    from typing import Any

_log = log.get("client")

_NAME_SOURCE = {"tools/call": "name", "prompts/get": "name", "resources/read": "uri"}
_PLAIN = re.compile(r"[!-~](?:[ -~\t]*[!-~])?")
_SENTINEL = re.compile(r"=\?base64\?.*\?=", re.DOTALL)


def encode_header_value(value: str | int | bool) -> str:
    """Make a value safe for a header, as the specification describes."""
    if isinstance(value, bool):
        return "true" if value else "false"
    text = str(value)
    if _PLAIN.fullmatch(text) and not _SENTINEL.fullmatch(text):
        return text
    encoded = base64.b64encode(text.encode("utf-8", "surrogatepass")).decode("ascii")
    return f"=?base64?{encoded}?="


#: Older servers may close a stream at any time and expect the client to come back.
#: After so many vain attempts in a row, it stays away.
_MAX_FAILURES = 3
#: Seconds between two attempts, unless the server names a number.
_PAUSE_SECONDS = 1.0
#: A stream that was open this long was not a failure.
_STEADY_SECONDS = 10.0
#: How often a server may say that it is at another address.
_MAX_MOVES = 5
#: How long a server may take to notice that we are leaving.
_BYE_SECONDS = 2.0


class EventStream:
    """The server-sent events of one stream, which may arrive over several connections."""

    def __init__(self) -> None:
        #: Where to go on, if the server has said so.
        self.last_id = ""
        #: How long to wait before that.
        self.pause = _PAUSE_SECONDS

    def read(self, lines: Iterator[bytes]) -> Iterator[bytes]:
        """Yield the data of each event that has any."""
        data: list[bytes] = []
        last_id = self.last_id
        for raw in lines:
            line = raw.rstrip(b"\r\n")
            if not line:
                self.last_id = last_id
                message, data = b"\n".join(data), []
                if message:
                    yield message
                continue
            field, _, value = line.partition(b":")
            value = value[1:] if value.startswith(b" ") else value
            if field == b"data":
                data.append(value)
            elif field == b"id" and b"\0" not in value:
                last_id = value.decode("latin-1")
            elif field == b"retry" and value.isdigit():
                self.pause = int(value) / 1000


def _target(parts: urllib.parse.SplitResult) -> str:
    return (parts.path or "/") + (f"?{parts.query}" if parts.query else "")


class HttpLink(Link):
    per_request = True

    def __init__(
        self,
        url: str,
        *,
        token: str | None = None,
        headers: Mapping[str, str] | None = None,
        connect_seconds: float = 10.0,
    ) -> None:
        parts = urllib.parse.urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise TransportError(f"not an HTTP URL: {url}")
        self.url = url
        self._https = parts.scheme == "https"
        self._host = parts.hostname
        self._port = parts.port
        self._target = _target(parts)
        self._moves = 0
        self._headers = dict(headers or {})
        if token is not None:
            self._headers["Authorization"] = f"Bearer {token}"
        self._connect_seconds = connect_seconds
        self._lock = threading.Lock()
        #: What has to be shut to end a request, or the stream that belongs to none.
        self._open: dict[tuple[bool, str | int] | None, socket.socket] = {}
        self._session_id: str | None = None
        self._version: str | None = None
        self._legacy = False
        self._closed = False
        self._end = threading.Event()
        #: Set by the client: maps a tool name to its mirrored parameters.
        self.param_headers: Callable[[str], dict[str, tuple[str, ...]]] | None = None

    def open(self) -> None:
        pass  # each request opens its own connection

    def _prepare(self) -> http.client.HTTPConnection:
        kind = http.client.HTTPSConnection if self._https else http.client.HTTPConnection
        return kind(self._host, self._port, timeout=self._connect_seconds)

    def _connect(self) -> http.client.HTTPConnection:
        connection = self._prepare()
        try:
            connection.connect()
        except OSError as exc:
            raise TransportError(f"cannot connect to {self.url}: {said_by_system(exc)}") from exc
        assert connection.sock is not None
        connection.sock.settimeout(None)  # the client enforces its own deadlines
        return connection

    def _remember(
        self, key: tuple[bool, str | int] | None, connection: http.client.HTTPConnection
    ) -> socket.socket:
        """Make sure that a connection ends together with this link.

        Its socket is what counts. If the server wants to close the connection after
        the response, ``http.client`` lets go of the socket, and only the response,
        which may take forever, still has it.
        """
        sock: socket.socket = connection.sock
        with self._lock:
            if not self._closed:
                self._open[key] = sock
                return sock
        connection.close()  # somebody was faster
        raise TransportError("the connection is closed")

    def _forget(self, key: tuple[bool, str | int] | None, sock: socket.socket) -> None:
        with self._lock:
            if self._open.get(key) is sock:
                del self._open[key]

    def _build_headers(self, message: dict[str, Any] | None) -> dict[str, str]:
        headers = {**self._headers, "Accept": "application/json, text/event-stream"}
        headers["User-Agent"] = "hallway"
        if self._session_id is not None:
            headers["Mcp-Session-Id"] = self._session_id
        if message is None:
            if self._version:
                headers["MCP-Protocol-Version"] = self._version
            return headers
        headers["Content-Type"] = "application/json"
        params = message.get("params") or {}
        meta = versions.raw_meta(params)
        modern_version = meta.get(versions.META_PROTOCOL_VERSION)
        if modern_version is None:
            if self._version and message.get("method") != "initialize":
                headers["MCP-Protocol-Version"] = self._version
            return headers
        method = message["method"]
        headers["MCP-Protocol-Version"] = modern_version
        headers["Mcp-Method"] = method
        source = _NAME_SOURCE.get(method)
        if source is not None and isinstance(params.get(source), str):
            headers["Mcp-Name"] = encode_header_value(params[source])
        if method == "tools/call" and self.param_headers is not None:
            for name, path in self.param_headers(params["name"]).items():
                value = params.get("arguments")
                for step in path:
                    value = value.get(step) if isinstance(value, dict) else None
                if value is not None:
                    headers[f"Mcp-Param-{name}"] = encode_header_value(value)
        return headers

    def send(self, payload: bytes, message: dict[str, Any]) -> None:
        if self._closed:
            raise TransportError("the connection is closed")
        connection = self._connect()
        if "method" not in message or "id" not in message:
            self._send_one_way(connection, payload, message)
            return
        key = jsonrpc.id_key(message["id"])
        sock = self._remember(key, connection)
        try:
            connection.request("POST", self._target, payload, self._build_headers(message))
        except (OSError, http.client.HTTPException) as exc:
            self._forget(key, sock)
            connection.close()
            raise TransportError(f"cannot send to {self.url}: {exc}") from exc
        threading.Thread(
            target=self._receive,
            args=(connection, sock, message, key),
            name="hallway-http",
            daemon=True,
        ).start()

    def _send_one_way(
        self, connection: http.client.HTTPConnection, payload: bytes, message: dict[str, Any]
    ) -> None:
        """Send something that has no answer, except that it has arrived."""
        connection.sock.settimeout(self._connect_seconds)  # nobody else watches the time
        try:
            connection.request("POST", self._target, payload, self._build_headers(message))
        except (OSError, http.client.HTTPException) as exc:
            connection.close()
            raise TransportError(f"cannot send to {self.url}: {exc}") from exc
        try:
            with connection.getresponse() as response:
                response.read()
                if response.status >= 400:
                    _log.debug("the server refused a notification: HTTP %d", response.status)
        except (OSError, http.client.HTTPException) as exc:
            _log.debug("sending a notification failed: %s", exc)
        finally:
            connection.close()

    def _receive(
        self,
        connection: http.client.HTTPConnection,
        sock: socket.socket,
        message: dict[str, Any],
        key: tuple[bool, str | int],
    ) -> None:
        """Read the response to one request on its own thread."""
        events = EventStream()
        problem, status = "the server closed the connection without an answer", 0
        try:
            with connection.getresponse() as response:
                status = response.status
                if status in (307, 308) and self._follow(response.headers.get("Location")):
                    self.send(jsonrpc.encode(message), message)
                    return
                if message.get("method") == "initialize" and status == 200:
                    self._session_id = response.headers.get("Mcp-Session-Id")
                media_type = (response.headers.get("Content-Type") or "").split(";")[0].strip()
                if media_type == "text/event-stream" and status == 200:
                    problem, status = "the stream ended without an answer", 0
                    for data in events.read(iter(response.readline, b"")):
                        self.on_message(data)
                else:
                    body = response.read(MAX_MESSAGE_BYTES)
                    problem = f"HTTP {status}: {self._plain_response(media_type, body, message)}"
                    if status in (301, 302, 303, 307, 308):
                        problem = f"it has moved to {response.headers.get('Location')}"
        except (OSError, http.client.HTTPException, TransportError, ValueError) as exc:
            problem, status = f"the connection broke: {exc}", 0
        finally:
            self._forget(key, sock)
            connection.close()
        if self._legacy and events.last_id:
            self._resume(events, message["id"])
        # Ends the wait if no answer came. Ignored after a real one.
        self.on_message(jsonrpc.encode(transport_failure(message["id"], problem, status)))

    def _follow(self, location: str | None) -> bool:
        """Use another path from now on, because the server says so.

        Many servers do that for an address with a slash at the end. They cannot
        send us to another server, because our password does not belong there.
        """
        parts = urllib.parse.urlsplit(urllib.parse.urljoin(self.url, location or ""))
        own = urllib.parse.urlsplit(self.url)
        if location is None or (parts.scheme, parts.netloc) != (own.scheme, own.netloc):
            return False
        self._moves += 1
        self._target = _target(parts)
        return self._moves <= _MAX_MOVES

    def _resume(self, events: EventStream, request_id: str | int) -> None:
        """Go on with a stream that ended without the answer (legacy servers only)."""
        failures = 0
        while failures < _MAX_FAILURES and self.is_waiting(request_id):
            if self._end.wait(events.pause) or not self.is_waiting(request_id):
                return
            try:
                with self._get(events, request_id) as response:
                    if response.status != 200:
                        return
                    for data in events.read(iter(response.readline, b"")):
                        self.on_message(data)
                        if not self.is_waiting(request_id):
                            return
                failures = 0
            except (OSError, http.client.HTTPException, TransportError, ValueError) as exc:
                _log.debug("going on with a stream failed: %s", exc)
                failures += 1

    @contextlib.contextmanager
    def _get(
        self, events: EventStream, request_id: str | int | None = None
    ) -> Iterator[http.client.HTTPResponse]:
        """Open a stream, or go on with one."""
        connection = self._connect()
        key = jsonrpc.id_key(request_id) if request_id is not None else None
        sock = self._remember(key, connection)
        try:
            headers = self._build_headers(None)
            if events.last_id:
                headers["Last-Event-ID"] = events.last_id
            connection.request("GET", self._target, headers=headers)
            with connection.getresponse() as response:
                yield response
        finally:
            self._forget(key, sock)
            connection.close()

    def _plain_response(self, media_type: str, body: bytes, message: dict[str, Any]) -> str:
        """Pass on a response that is not a stream. Returns what it says."""
        text = body[:200].decode("utf-8", "replace").strip() or "no details"
        if media_type != "application/json":
            return text
        try:
            reply = jsonrpc.decode(body)
            if jsonrpc.classify(reply) != jsonrpc.RESPONSE:
                return text
        except RpcError:
            return text
        if reply.get("id") is not None:
            self.on_message(body)
            return text
        # Refused before the id was read, so this is about the HTTP request.
        # Errors defined by MCP still tell the client something.
        error = reply["error"]
        if error.get("code") in jsonrpc.MCP_CODES:
            self.on_message(jsonrpc.encode({**reply, "id": message["id"]}))
        return str(error.get("message", text))

    def cancel(self, request_id: str | int) -> bool:
        if self._legacy:
            return False  # there a notification is needed
        with self._lock:
            sock = self._open.get(jsonrpc.id_key(request_id))
        if sock is not None:
            _shut(sock)
        return True

    def negotiated(self, version: str, legacy: bool) -> None:
        self._version = version
        self._legacy = legacy
        if legacy and self._session_id is not None:
            threading.Thread(target=self._listen, name="hallway-http", daemon=True).start()

    def _listen(self) -> None:
        """Read messages that belong to no request (legacy sessions only)."""
        was_open = False
        failures = 0
        events = EventStream()
        while not self._closed and failures <= _MAX_FAILURES:
            started = time.monotonic()
            try:
                with self._get(events) as response:
                    if response.status != 200:
                        break  # servers may refuse to offer this stream
                    was_open = True
                    for data in events.read(iter(response.readline, b"")):
                        self.on_message(data)
            except (OSError, http.client.HTTPException, TransportError, ValueError) as exc:
                if not self._closed:
                    _log.debug("the notification stream ended: %s", exc)
            # One that always ends at once must not keep a phone busy.
            is_steady = time.monotonic() - started > _STEADY_SECONDS
            failures = 0 if is_steady else failures + 1
            self._end.wait(events.pause * 2 ** max(failures - 1, 0))
        if was_open and not self._closed:
            self.on_quiet("the server does not report changes any more")

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            still_open = list(self._open.values())
        self._end.set()
        for sock in still_open:
            _shut(sock)
        if self._session_id is not None:
            try:
                connection = self._connect()
                connection.sock.settimeout(_BYE_SECONDS)
                connection.request("DELETE", self._target, headers=self._build_headers(None))
                connection.getresponse().read()
                connection.close()
            except (OSError, http.client.HTTPException, TransportError):
                pass
        self.on_closed("the connection was closed")


def _shut(sock: socket.socket) -> None:
    """Wake up a thread that is blocked reading from it."""
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
