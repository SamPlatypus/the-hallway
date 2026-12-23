"""The client's end of the Streamable HTTP transport."""

from __future__ import annotations

import base64
import http.client
import re
import socket
import threading
import urllib.parse

from .. import log
from ..errors import RpcError, TransportError
from ..protocol import jsonrpc, versions
from .links import MAX_MESSAGE_BYTES, Link, transport_failure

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


def iter_sse(lines: Iterator[bytes]) -> Iterator[bytes]:
    """Yield the data of each server-sent event."""
    data: list[bytes] = []
    for raw in lines:
        line = raw.rstrip(b"\r\n")
        if not line:
            if data:
                yield b"\n".join(data)
                data = []
            continue
        field, _, value = line.partition(b":")
        if field == b"data":
            data.append(value[1:] if value.startswith(b" ") else value)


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
        self._target = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
        self._headers = dict(headers or {})
        if token is not None:
            self._headers["Authorization"] = f"Bearer {token}"
        self._connect_seconds = connect_seconds
        self._lock = threading.Lock()
        self._open: dict[tuple[bool, str | int], http.client.HTTPConnection] = {}
        self._session_id: str | None = None
        self._version: str | None = None
        self._legacy = False
        self._closed = False
        self._stream: http.client.HTTPConnection | None = None
        #: Set by the client: maps a tool name to its mirrored parameters.
        self.param_headers: Callable[[str], dict[str, tuple[str, ...]]] | None = None

    def open(self) -> None:
        pass  # each request opens its own connection

    def _connect(self) -> http.client.HTTPConnection:
        kind = http.client.HTTPSConnection if self._https else http.client.HTTPConnection
        connection = kind(self._host, self._port, timeout=self._connect_seconds)
        try:
            connection.connect()
        except OSError as exc:
            raise TransportError(f"cannot connect to {self.url}: {exc}") from exc
        assert connection.sock is not None
        connection.sock.settimeout(None)  # the client enforces its own deadlines
        return connection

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
        is_request = "method" in message and "id" in message
        key = jsonrpc.id_key(message["id"]) if is_request else None
        if key is not None:
            with self._lock:
                self._open[key] = connection
        try:
            connection.request("POST", self._target, payload, self._build_headers(message))
        except (OSError, http.client.HTTPException) as exc:
            connection.close()
            raise TransportError(f"cannot send to {self.url}: {exc}") from exc
        if key is None:
            try:
                with connection.getresponse() as response:
                    response.read()
                    if response.status >= 400:
                        _log.debug("the server refused a notification: HTTP %d", response.status)
            except (OSError, http.client.HTTPException) as exc:
                _log.debug("sending a notification failed: %s", exc)
            finally:
                connection.close()
            return
        threading.Thread(
            target=self._receive, args=(connection, message, key), name="hallway-http", daemon=True
        ).start()

    def _receive(
        self,
        connection: http.client.HTTPConnection,
        message: dict[str, Any],
        key: tuple[bool, str | int],
    ) -> None:
        """Read the response to one request on its own thread."""
        problem, status = "the server closed the connection without an answer", 0
        try:
            with connection.getresponse() as response:
                status = response.status
                if message.get("method") == "initialize" and status == 200:
                    self._session_id = response.headers.get("Mcp-Session-Id")
                media_type = (response.headers.get("Content-Type") or "").split(";")[0].strip()
                if media_type == "text/event-stream" and status == 200:
                    problem, status = "the stream ended without an answer", 0
                    for data in iter_sse(iter(response.readline, b"")):
                        self.on_message(data)
                else:
                    body = response.read(MAX_MESSAGE_BYTES)
                    problem = f"HTTP {status}: {self._plain_response(media_type, body, message)}"
        except (OSError, http.client.HTTPException, ValueError) as exc:
            problem, status = f"the connection broke: {exc}", 0
        finally:
            with self._lock:
                self._open.pop(key, None)
            connection.close()
        # Ends the wait if no answer came. Ignored after a real one.
        self.on_message(jsonrpc.encode(transport_failure(message["id"], problem, status)))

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
        if "id" in reply:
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
            connection = self._open.get(jsonrpc.id_key(request_id))
        if connection is not None:
            _shut(connection)
        return True

    def negotiated(self, version: str, legacy: bool) -> None:
        self._version = version
        self._legacy = legacy
        if legacy and self._session_id is not None:
            threading.Thread(target=self._listen, name="hallway-http", daemon=True).start()

    def _listen(self) -> None:
        """Read messages that belong to no request (legacy sessions only)."""
        try:
            connection = self._connect()
            self._stream = connection
            connection.request("GET", self._target, headers=self._build_headers(None))
            with connection.getresponse() as response:
                if response.status != 200:
                    return  # servers may refuse to offer this stream
                for data in iter_sse(iter(response.readline, b"")):
                    self.on_message(data)
        except (OSError, http.client.HTTPException, TransportError, ValueError) as exc:
            if not self._closed:
                _log.debug("the notification stream ended: %s", exc)
        finally:
            if self._stream is not None:
                self._stream.close()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        with self._lock:
            connections = list(self._open.values())
        if self._stream is not None:
            connections.append(self._stream)
        for connection in connections:
            _shut(connection)
        if self._session_id is not None:
            try:
                connection = self._connect()
                connection.request("DELETE", self._target, headers=self._build_headers(None))
                connection.getresponse().read()
                connection.close()
            except (OSError, http.client.HTTPException, TransportError):
                pass
        self.on_closed("the connection was closed")


def _shut(connection: http.client.HTTPConnection) -> None:
    """Wake up a thread that is blocked reading from the connection."""
    sock = connection.sock
    if sock is not None:
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
