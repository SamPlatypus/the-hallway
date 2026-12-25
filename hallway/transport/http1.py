"""A small, strict HTTP/1.1 parser and response writer.

It understands exactly what MCP clients send and refuses everything ambiguous,
such as repeated Content-Length headers. ``http.server`` would add about 28 ms
and 8 MB to start-up on a phone and needs one thread per connection.

Pure code: bytes in, objects out. No sockets.
"""

from __future__ import annotations

import re
import time

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

REASONS = {
    200: "OK",
    202: "Accepted",
    204: "No Content",
    400: "Bad Request",
    401: "Unauthorized",
    403: "Forbidden",
    404: "Not Found",
    405: "Method Not Allowed",
    406: "Not Acceptable",
    408: "Request Timeout",
    411: "Length Required",
    413: "Content Too Large",
    415: "Unsupported Media Type",
    417: "Expectation Failed",
    422: "Unprocessable Content",
    429: "Too Many Requests",
    431: "Request Header Fields Too Large",
    500: "Internal Server Error",
    501: "Not Implemented",
    503: "Service Unavailable",
    505: "HTTP Version Not Supported",
}

_TOKEN = re.compile(rb"[!#$%&'*+\-.^_`|~0-9A-Za-z]+")
_REQUEST_LINE = re.compile(rb"([!#$%&'*+\-.^_`|~0-9A-Za-z]+) ([!-~]+) HTTP/([0-9])\.([0-9])")
_FORBIDDEN_IN_VALUE = re.compile(rb"[\x00-\x08\x0a-\x1f\x7f]")
_CHUNK_SIZE = re.compile(rb"([0-9A-Fa-f]{1,8})[ \t]*(?:;[^\r\n]*)?")

#: Two values for one of these could be understood in two ways.
_NEVER_REPEATED = frozenset(
    {"host", "content-length", "transfer-encoding", "content-type", "authorization", "origin"}
)


class HttpError(Exception):
    """The request cannot be processed; answer with ``status`` and close."""

    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


class HttpRequest:
    __slots__ = ("body", "headers", "keep_alive", "method", "path", "query", "repeated", "version")

    def __init__(self, method: str, target: str, version: tuple[int, int]) -> None:
        self.method = method
        self.version = version
        self.path, _, self.query = target.partition("?")
        #: Names in lower case. Repeated headers are joined with commas.
        self.headers: dict[str, str] = {}
        self.repeated: set[str] = set()
        self.body = b""
        self.keep_alive = version >= (1, 1)

    def accepts(self, media_type: str) -> bool:
        """Whether the Accept header allows a media type. No header allows all."""
        accept = self.headers.get("accept")
        if accept is None:
            return True
        family = media_type.split("/")[0] + "/*"
        for item in accept.split(","):
            name, *parameters = item.split(";")
            if name.strip().lower() in (media_type, family, "*/*"):
                rejected = any(re.fullmatch(r"\s*q=0(\.0*)?\s*", p) for p in parameters)
                return not rejected
        return False


class RequestParser:
    """Turns received bytes into requests. Call :meth:`next` after each feed."""

    _HEAD, _BODY, _CHUNK, _CHUNK_DATA, _TRAILER = range(5)

    def __init__(
        self,
        *,
        max_head: int = 64 * 1024,
        max_headers: int = 100,
        max_body: int | Callable[[HttpRequest], int] = 4 * 1024 * 1024,
    ) -> None:
        """``max_body`` can also depend on the request, of which only the head is known then."""
        self._max_head = max_head
        self._max_headers = max_headers
        self._room = max_body
        self._max_body = 0  # for the current request
        self._buffer = bytearray()
        self._state = self._HEAD
        self._request: HttpRequest | None = None
        self._remaining = 0
        self._body = bytearray()
        #: Set when the client waits for "100 Continue" before it sends a body.
        self.expects_continue = False

    def feed(self, data: bytes) -> None:
        self._buffer += data

    @property
    def buffered(self) -> int:
        return len(self._buffer)

    @property
    def idle(self) -> bool:
        """True between requests, when nothing of the next one has arrived."""
        return self._state == self._HEAD and not self._buffer

    def next(self) -> HttpRequest | None:
        """The next complete request, or ``None`` if more input is needed."""
        while True:
            if self._state == self._HEAD:
                if not self._parse_head():
                    return None
            elif self._state == self._BODY:
                if len(self._buffer) < self._remaining:
                    return None
                self._body += self._take(self._remaining)
                return self._complete()
            elif self._state == self._CHUNK:
                if not self._parse_chunk_size():
                    return None
            elif self._state == self._CHUNK_DATA:
                if len(self._buffer) < self._remaining + 2:
                    return None
                self._body += self._take(self._remaining)
                if self._take(2) != b"\r\n":
                    raise HttpError(400, "malformed chunk")
                self._state = self._CHUNK
            else:
                done = self._parse_trailer()
                if done is None:
                    return None
                if done:
                    return self._complete()

    def _take(self, count: int) -> bytes:
        piece = bytes(self._buffer[:count])
        del self._buffer[:count]
        return piece

    def _complete(self) -> HttpRequest:
        request = self._request
        assert request is not None
        request.body = bytes(self._body)
        self._body = bytearray()
        self._request = None
        self._state = self._HEAD
        self.expects_continue = False
        return request

    def _parse_head(self) -> bool:
        while self._buffer.startswith(b"\r\n"):  # allowed before a request line
            del self._buffer[:2]
        end = self._buffer.find(b"\r\n\r\n")
        if end < 0:
            if len(self._buffer) > self._max_head:
                raise HttpError(431, "the request headers are too large")
            return False
        if end > self._max_head:
            raise HttpError(431, "the request headers are too large")
        lines = self._take(end + 4)[:-4].split(b"\r\n")
        match = _REQUEST_LINE.fullmatch(lines[0])
        if match is None:
            raise HttpError(400, "malformed request line")
        if match[3] != b"1":
            raise HttpError(505, "only HTTP/1.1 is supported")
        target = match[2].decode("ascii")
        if not target.startswith("/"):
            # Absolute form, as sent to proxies: http://127.0.0.1:8642/mcp
            absolute = re.fullmatch(r"https?://[^/?#]+(/[^#]*)?", target, re.IGNORECASE)
            if absolute is None and target != "*":
                raise HttpError(400, "malformed request target")
            target = (absolute[1] if absolute else None) or "/"
        request = HttpRequest(match[1].decode("ascii"), target, (1, int(match[4])))
        if len(lines) - 1 > self._max_headers:
            raise HttpError(431, "too many request headers")
        for line in lines[1:]:
            self._parse_header(request, line)
        self._start_body(request)
        return True

    @staticmethod
    def _parse_header(request: HttpRequest, line: bytes) -> None:
        name, colon, value = line.partition(b":")
        # This also refuses folded lines and spaces before the colon.
        if not colon or _TOKEN.fullmatch(name) is None:
            raise HttpError(400, "malformed header")
        value = value.strip(b" \t")
        if _FORBIDDEN_IN_VALUE.search(value):
            raise HttpError(400, "a header contains control characters")
        key = name.decode("ascii").lower()
        text = value.decode("latin-1")
        if key in request.headers:
            if key in _NEVER_REPEATED:
                raise HttpError(400, f"repeated {key} header")
            request.repeated.add(key)
            text = f"{request.headers[key]}, {text}"
        request.headers[key] = text

    def _start_body(self, request: HttpRequest) -> None:
        headers = request.headers
        if request.version >= (1, 1) and "host" not in headers:
            raise HttpError(400, "the Host header is missing")
        connection = {part.strip().lower() for part in headers.get("connection", "").split(",")}
        if "close" in connection:
            request.keep_alive = False
        elif request.version == (1, 0):
            request.keep_alive = "keep-alive" in connection
        self._request = request
        self._body = bytearray()
        self._max_body = self._room(request) if callable(self._room) else self._room
        encoding = headers.get("transfer-encoding")
        length = headers.get("content-length")
        if encoding is not None:
            if length is not None:
                raise HttpError(400, "both Content-Length and Transfer-Encoding are present")
            if encoding.lower() != "chunked" or request.version < (1, 1):
                raise HttpError(501, "unsupported transfer encoding")
            self._state = self._CHUNK
        else:
            if length is not None and re.fullmatch(r"[0-9]{1,18}", length) is None:
                raise HttpError(400, "malformed Content-Length")
            self._remaining = int(length or 0)
            if self._remaining > self._max_body:
                raise HttpError(413, f"the request body is larger than {self._max_body} bytes")
            self._state = self._BODY
        expect = headers.get("expect")
        if expect is not None:
            if expect.lower() != "100-continue":
                raise HttpError(417, "unsupported expectation")
            self.expects_continue = request.version >= (1, 1)

    def _parse_chunk_size(self) -> bool:
        end = self._buffer.find(b"\r\n")
        if end < 0:
            if len(self._buffer) > 1024:
                raise HttpError(400, "malformed chunk")
            return False
        match = _CHUNK_SIZE.fullmatch(self._take(end + 2)[:-2])
        if match is None:
            raise HttpError(400, "malformed chunk")
        self._remaining = int(match[1], 16)
        if len(self._body) + self._remaining > self._max_body:
            raise HttpError(413, f"the request body is larger than {self._max_body} bytes")
        if self._remaining:
            self._state = self._CHUNK_DATA
        else:
            self._state = self._TRAILER
            self._remaining = self._max_head
        return True

    def _parse_trailer(self) -> bool | None:
        """True at the end, False after skipping a line, None if input is missing."""
        end = self._buffer.find(b"\r\n")
        if end < 0:
            if len(self._buffer) > self._remaining:
                raise HttpError(431, "the request trailers are too large")
            return None
        self._remaining -= end + 2
        if self._remaining < 0:
            raise HttpError(431, "the request trailers are too large")
        return self._take(end + 2) == b"\r\n"


_DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_MONTHS = (
    *("Jan", "Feb", "Mar", "Apr", "May", "Jun"),
    *("Jul", "Aug", "Sep", "Oct", "Nov", "Dec"),
)


def http_date(when: float | None = None) -> str:
    """An HTTP date. ``strftime`` is avoided because it follows the locale."""
    t = time.gmtime(when)
    return (
        f"{_DAYS[t.tm_wday]}, {t.tm_mday:02} {_MONTHS[t.tm_mon - 1]} {t.tm_year} "
        f"{t.tm_hour:02}:{t.tm_min:02}:{t.tm_sec:02} GMT"
    )


def head(status: int, headers: Iterable[tuple[str, str]]) -> bytes:
    """The status line and headers of a response."""
    lines = [f"HTTP/1.1 {status} {REASONS.get(status, 'Unknown')}", f"Date: {http_date()}"]
    lines += [f"{name}: {value}" for name, value in headers]
    return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")


def chunk(data: bytes) -> bytes:
    return b"%x\r\n%s\r\n" % (len(data), data)


LAST_CHUNK = b"0\r\n\r\n"


def sse_event(payload: bytes) -> bytes:
    """One server-sent event. The payload must not contain line breaks."""
    return b"event: message\ndata: " + payload + b"\n\n"


SSE_COMMENT = b":\n\n"
