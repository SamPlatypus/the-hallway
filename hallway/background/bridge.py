"""``hallway connect``: the server in the background as a program on stdio.

Clients such as llama.cpp start a program and talk to its standard streams. If
that is this one, they all share the server in the background.

A client does not notice when that server starts again. Its handshake and its
subscriptions are repeated, and whatever has no answer yet is asked again. Only a
tool that was running then has failed, because nobody knows how far it got.

If somebody stops the server, it stays stopped until a client needs it.
"""

from __future__ import annotations

import collections
import json
import os
import select
import socket
import sys
import time

from ..errors import HallwayError, RpcError
from ..home import Home
from ..protocol import jsonrpc, versions
from ..transport.framing import LineSplitter
from .lock import holder

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable
    from typing import Any

    Message = dict[str, Any]
    #: Connects to the server. If it is not running: starts it, or returns None.
    Connect = Callable[[bool], socket.socket | None]

#: Larger than what a server accepts, so that it can explain that itself.
_MAX_LINE = 32 << 20
#: Stop reading while this much waits for the other side.
_MAX_WAITING = 8 << 20
#: As much as a pipe takes without making this process wait.
_PIECE = 4096
#: How long a server may take to start again.
_CONNECT_SECONDS = 60.0
#: What the client gets after it has closed its side.
_LAST_SECONDS = 5.0

_UNFINISHED = (
    "The server ended in the middle of this. Check whether it was done before trying again"
)
_LISTEN = "subscriptions/listen"
_LISTS = {
    "toolsListChanged": "tools",
    "promptsListChanged": "prompts",
    "resourcesListChanged": "resources",
}


class Bridge:
    """Passes messages on in both directions. Runs on a single thread."""

    def __init__(self, connect: Connect, source: int = 0, target: int = 1) -> None:
        self._connect = connect
        self._source = source
        self._target = target
        self._socket: socket.socket | None = None
        self._client_lines = LineSplitter(_MAX_LINE)
        self._server_lines = LineSplitter(_MAX_LINE)
        #: What waits for the server: the rest of a line, and whose request it is.
        self._to_server: collections.deque[tuple[memoryview, Any]] = collections.deque()
        self._to_server_bytes = 0
        self._to_client = bytearray()
        #: The client's requests that have no answer yet.
        self._open: dict[Any, Message] = {}
        #: Those that the server has turned down because it was stopping.
        self._refused: set[Any] = set()
        #: The server's requests that the client has not answered yet.
        self._questions: dict[Any, str | int] = {}
        #: What to do with answers to requests that did not come from the client.
        self._own: dict[Any, Callable[[Message], None]] = {}
        self._count = 0
        #: Subscriptions that the client knows, but the server does not yet.
        self._renewed: set[Any] = set()
        # What a legacy client has told its server.
        self._handshake: Message | None = None
        self._is_initialized = False
        self._level: Message | None = None
        self._subscribed: dict[str, Message] = {}

    def run(self, first: socket.socket | None = None) -> int:
        """Go on until the client is gone. Raises :class:`HallwayError` without a server.

        ``first`` is a connection that exists already.
        """
        self._socket = first
        end: float | None = None
        try:
            while end is None or (self._is_busy() and time.monotonic() < end):
                ready = self._wait(end)
                if ready.get(self._target):
                    del self._to_client[: os.write(self._target, self._to_client[:_PIECE])]
                if ready.get(self._source) and not self._read_client():
                    end = time.monotonic() + _LAST_SECONDS
                sock = self._socket
                if sock is not None and sock.fileno() in ready:
                    self._serve(sock, ready[sock.fileno()])
                if self._socket is None and any(key for _, key in self._to_server):
                    self._begin_again(must=True)
        except BrokenPipeError:
            pass  # the client does not read any more
        finally:
            if self._socket is not None:
                self._socket.close()
        return 0

    def _is_busy(self) -> bool:
        """Whether something is still on its way."""
        if self._to_client or self._is_asking():
            return True
        return self._socket is not None and bool(self._to_server)

    def _is_asking(self) -> bool:
        """Whether the client waits for an answer."""
        return any(message["method"] != _LISTEN for message in self._open.values())

    def _wait(self, end: float | None) -> dict[int, int]:
        poll = select.poll()
        if end is None and (self._to_server_bytes < _MAX_WAITING or self._socket is None):
            poll.register(self._source, select.POLLIN)
        if self._to_client:
            poll.register(self._target, select.POLLOUT)
        if self._socket is not None:
            mask = select.POLLIN if len(self._to_client) < _MAX_WAITING else 0
            mask |= select.POLLOUT if self._to_server else 0
            if mask:
                poll.register(self._socket, mask)
        left = None if end is None else max(0, end - time.monotonic()) * 1000
        return dict(poll.poll(left))

    # -- what the client says --------------------------------------------

    def _read_client(self) -> bool:
        """Read from the client. False if it has closed its side."""
        try:
            data = os.read(self._source, 65536)
        except OSError:
            data = b""
        lines = (
            list(self._client_lines.feed(data)) if data else [self._client_lines.finish() or b""]
        )
        for line in lines:
            if line is None:
                problem = f"Invalid Request: the message is larger than {_MAX_LINE} bytes"
                self._tell(jsonrpc.error(None, RpcError(jsonrpc.INVALID_REQUEST, problem)))
            elif line:
                self._send(line, self._note(line))
        return bool(data)

    def _note(self, line: bytes) -> Any:
        """Remember what a next server would have to know. Returns the key of the request."""
        key = None
        for message in _messages(line):
            method, params = message.get("method"), message.get("params")
            params = params if isinstance(params, dict) else {}
            if method is None:
                self._questions.pop(_key(message), None)
            elif "id" not in message:
                if method == "notifications/initialized":
                    self._is_initialized = True
                elif method == "notifications/cancelled":
                    self._open.pop(_key(params, "requestId"), None)
            elif _key(message) is not None:
                key = _key(message)
                self._open[key] = message
                if method == "initialize":
                    self._handshake = message
                    self._is_initialized = False
                    self._level = None
                    self._subscribed = {}
                elif method == "logging/setLevel":
                    self._level = message
                elif method == "resources/subscribe":
                    self._subscribed[str(params.get("uri"))] = message
                elif method == "resources/unsubscribe":
                    self._subscribed.pop(str(params.get("uri")), None)
        return key

    # -- what the server says --------------------------------------------

    def _serve(self, sock: socket.socket, events: int) -> None:
        try:
            if events & select.POLLOUT and self._to_server:
                line, _ = self._to_server[0]
                sent = sock.send(line[: 1 << 20], socket.MSG_DONTWAIT)
                self._to_server_bytes -= sent
                if sent < len(line):
                    # From now on, nobody can say that it was not sent.
                    self._to_server[0] = line[sent:], None
                else:
                    self._to_server.popleft()
            if events & ~select.POLLOUT:
                data = sock.recv(65536, socket.MSG_DONTWAIT)
                if not data:
                    self._lost()
                    return
                for text in self._server_lines.feed(data):
                    if text is None:
                        print(
                            "hallway: the server sent a message that is too long", file=sys.stderr
                        )
                    else:
                        self._pass_on(text)
        except BlockingIOError:
            pass
        except OSError:
            self._lost()

    def _pass_on(self, line: bytes) -> None:
        messages = _messages(line)
        wanted = [message for message in messages if self._is_for_client(message)]
        if len(wanted) == len(messages):
            self._to_client += line + b"\n"
        elif wanted:
            self._to_client += jsonrpc.encode(wanted) + b"\n"

    def _is_for_client(self, message: Message) -> bool:
        """Whether the client should see a message. Otherwise deal with it here."""
        key, method = _key(message), message.get("method")
        if method is None:
            if key in self._own:
                self._own.pop(key)(message)
                return False
            request = self._open.pop(key, None)
            if request is not None and self._comes_again(request, message):
                self._open[key] = request
                return False
        elif "id" in message:
            self._questions[key] = message["id"]
        elif method == "notifications/cancelled":
            key = _key(message.get("params") or {}, "requestId")
            if self._open.get(key, {}).get("method") == _LISTEN:
                return False
            self._questions.pop(key, None)
        elif method == "notifications/subscriptions/acknowledged":
            params = message.get("params") or {}
            key = _key(params.get("_meta") or {}, versions.META_SUBSCRIPTION_ID)
            if key in self._renewed:
                self._renewed.discard(key)
                self._report_changes(params.get("notifications") or {}, params["_meta"])
                return False
        return True

    def _comes_again(self, request: Message, answer: Message) -> bool:
        """Whether a request has to be sent to the next server, because this one stops."""
        if request["method"] == _LISTEN:
            return "result" in answer
        problem = answer.get("error")
        if isinstance(problem, dict) and problem.get("message") == jsonrpc.NOT_BEGUN:
            self._refused.add(_key(request))
            return True
        return False

    # -- another server --------------------------------------------------

    def _lost(self) -> None:
        """The server is gone. Look for the next one, unless nobody needs it."""
        assert self._socket is not None
        self._socket.close()
        self._socket = None
        self._server_lines = LineSplitter(_MAX_LINE)
        self._own.clear()
        for request_id in self._questions.values():
            gone = {"requestId": request_id, "reason": "The server is gone"}
            self._tell(jsonrpc.notification("notifications/cancelled", gone))
        self._questions.clear()
        not_done = {key for _, key in self._to_server if key is not None} | self._refused
        self._to_server.clear()
        self._to_server_bytes = 0
        self._refused = set()
        for key, request in list(self._open.items()):
            if request["method"] == "tools/call" and key not in not_done:
                del self._open[key]
                self._fail(request, _UNFINISHED)
        self._begin_again(must=self._is_asking())

    def _begin_again(self, *, must: bool) -> None:
        """Connect to another server, and tell it what the one before knew."""
        # What the client has said in the meantime comes last.
        waiting = [entry for entry in self._to_server if entry[1] is None]
        self._to_server.clear()
        self._to_server_bytes = 0
        try:
            self._socket = self._connect(must)
        except HallwayError as exc:
            for request in self._open.values():
                self._fail(request, f"There is no server: {exc}")
            self._flush()
            raise
        if self._socket is None:
            return
        handshake = self._handshake
        if handshake is not None and _key(handshake) not in self._open:
            self._ask(handshake, self._greeted)
            if self._is_initialized:
                self._forward(jsonrpc.notification("notifications/initialized"))
            for told in (self._level, *self._subscribed.values()):
                if told is not None and _key(told) not in self._open:
                    self._ask(told, lambda answer: None)
        for key, request in self._open.items():
            if request["method"] == _LISTEN:
                self._renewed.add(key)
            self._forward(request, key)
        self._to_server.extend(waiting)
        self._to_server_bytes += sum(len(line) for line, _ in waiting)

    def _greeted(self, answer: Message) -> None:
        """A legacy client would hear about every change, so tell it what may have changed."""
        capabilities = (answer.get("result") or {}).get("capabilities") or {}
        if self._is_initialized:
            offered = {
                field: (capabilities.get(kind) or {}).get("listChanged")
                for field, kind in _LISTS.items()
            }
            self._report_changes({**offered, "resourceSubscriptions": list(self._subscribed)}, None)

    def _report_changes(self, wanted: Message, meta: Message | None) -> None:
        """Nobody has told the client what happened while there was no server."""
        more = {} if meta is None else {"_meta": meta}
        for field, kind in _LISTS.items():
            if wanted.get(field):
                method = f"notifications/{kind}/list_changed"
                self._tell(jsonrpc.notification(method, more or None))
        for uri in wanted.get("resourceSubscriptions") or ():
            method = "notifications/resources/updated"
            self._tell(jsonrpc.notification(method, {**more, "uri": uri}))

    # -- sending ---------------------------------------------------------

    def _send(self, line: bytes, key: Any) -> None:
        self._to_server.append((memoryview(line + b"\n"), key))
        self._to_server_bytes += len(line) + 1

    def _forward(self, message: Message, key: Any = None) -> None:
        self._send(jsonrpc.encode(message), key)

    def _ask(self, request: Message, handle: Callable[[Message], None]) -> None:
        """Repeat a request of the client whose answer it already has."""
        self._count += 1
        request_id = f"hallway-connect-{self._count}"
        self._own[jsonrpc.id_key(request_id)] = handle
        self._forward({**request, "id": request_id})

    def _tell(self, message: Message) -> None:
        self._to_client += jsonrpc.encode(message) + b"\n"

    def _fail(self, request: Message, text: str) -> None:
        self._tell(jsonrpc.error(request["id"], RpcError(jsonrpc.INTERNAL_ERROR, text)))

    def _flush(self) -> None:
        try:
            while self._to_client:
                del self._to_client[: os.write(self._target, self._to_client)]
        except OSError:
            pass


def _messages(line: bytes) -> list[Message]:
    """What a line contains. Some versions of the protocol allow several messages."""
    try:
        value = json.loads(line)
    except (ValueError, RecursionError):
        return []  # the other side will say what is wrong with it
    return [each for each in (value if isinstance(value, list) else [value]) if type(each) is dict]


def _key(message: Message, name: str = "id") -> Any:
    value = message.get(name)
    return jsonrpc.id_key(value) if isinstance(value, (str, int)) else None


def connector(home: Home) -> Connect:
    """Returns a function that connects to the server of a home."""

    def connect(must: bool) -> socket.socket | None:
        deadline = time.monotonic() + _CONNECT_SECONDS
        while True:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                sock.connect(home.socket)
                return sock
            except OSError:
                sock.close()
            if holder(home.lock) is None:
                if not must:
                    return None
                from . import control

                control.start(home.path)
            elif time.monotonic() > deadline:
                raise HallwayError("the server in the background does not answer")
            else:
                time.sleep(0.05)

    return connect
