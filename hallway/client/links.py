"""The client's end of each stream transport."""

from __future__ import annotations

import os
import subprocess
import threading

from .. import log
from ..errors import RpcError, TransportError
from ..protocol import jsonrpc
from ..transport.framing import LineSplitter, Outbox

TYPE_CHECKING = False
if TYPE_CHECKING:
    import socket
    from collections.abc import Callable, Mapping, Sequence
    from typing import IO, Any

    from ..server.core import Server

_log = log.get("client")

#: Largest message accepted from a server.
MAX_MESSAGE_BYTES = 32 * 1024 * 1024

#: Marks errors that a link made up because no answer arrived. Its value is the
#: HTTP status, 0 if there was no response at all, or ``None`` without HTTP.
TRANSPORT_KEY = "hallway/transport"


def transport_failure(
    request_id: str | int, problem: str, status: int | None = None
) -> dict[str, Any]:
    """The answer to a request that will never get a real one."""
    exc = RpcError(jsonrpc.INTERNAL_ERROR, problem, {TRANSPORT_KEY: status})
    return jsonrpc.error(request_id, exc)


class Link:
    """A two-way connection to a server.

    The client sets :attr:`on_message` and :attr:`on_closed` before calling
    :meth:`open`. Both are called on the link's own thread.
    """

    #: True if every request has its own response stream, as over HTTP.
    per_request = False

    on_message: Callable[[bytes], object]
    on_closed: Callable[[str], object]

    def open(self) -> None:
        raise NotImplementedError

    def send(self, payload: bytes, message: dict[str, Any]) -> None:
        """Send one message. ``message`` is the decoded form of ``payload``."""
        raise NotImplementedError

    def cancel(self, request_id: str | int) -> bool:
        """Cancel at the transport level. False if a notification is needed."""
        return False

    def negotiated(self, version: str, legacy: bool) -> None:
        """Told once the protocol version is known."""

    def close(self) -> None:
        raise NotImplementedError


class _StreamLink(Link):
    """Common parts of links that exchange lines of JSON."""

    def __init__(self) -> None:
        self._write_lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._closing = False

    def _start_reading(self, read: Callable[[], bytes]) -> None:
        self._thread = threading.Thread(
            target=self._read, args=(read,), name="hallway-client", daemon=True
        )
        self._thread.start()

    def _read(self, read: Callable[[], bytes]) -> None:
        lines = LineSplitter(MAX_MESSAGE_BYTES)
        reason = "the server closed the connection"
        try:
            while True:
                data = read()
                if not data:
                    break
                for line in lines.feed(data):
                    if line is None:
                        _log.warning("skipped a message that is larger than the limit")
                    else:
                        self.on_message(line)
        except (OSError, ValueError) as exc:
            reason = f"the connection broke: {exc}"
        self.on_closed("the connection was closed" if self._closing else reason)


class StdioLink(_StreamLink):
    """Starts a server as a child process."""

    def __init__(
        self,
        command: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        cwd: str | None = None,
        stderr: int | IO[Any] | None = None,
        exit_seconds: float = 5.0,
    ) -> None:
        super().__init__()
        self.command = list(command)
        self._env = {**os.environ, **env} if env else None
        self._cwd = cwd
        self._stderr = stderr
        self._exit_seconds = exit_seconds
        self.process: subprocess.Popen[bytes] | None = None

    def open(self) -> None:
        try:
            self.process = subprocess.Popen(
                self.command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=self._stderr,
                env=self._env,
                cwd=self._cwd,
                bufsize=0,
            )
        except OSError as exc:
            raise TransportError(f"cannot start {self.command[0]}: {exc}") from exc
        stdout = self.process.stdout
        assert stdout is not None
        fd = stdout.fileno()
        self._start_reading(lambda: os.read(fd, 65536))

    def send(self, payload: bytes, message: dict[str, Any]) -> None:
        assert self.process is not None
        stdin = self.process.stdin
        assert stdin is not None
        try:
            with self._write_lock:
                view = memoryview(payload + b"\n")
                while view:
                    view = view[stdin.write(view) :]
        except (OSError, ValueError) as exc:
            raise TransportError(f"the server is gone: {exc}") from exc

    def close(self) -> None:
        self._closing = True
        process = self.process
        if process is None:
            return
        assert process.stdin is not None
        assert process.stdout is not None
        try:
            process.stdin.close()  # asks the server to exit
        except OSError:
            pass
        for escalate in (process.terminate, process.kill, None):
            try:
                process.wait(self._exit_seconds)
                break
            except subprocess.TimeoutExpired:
                if escalate is not None:
                    escalate()
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(1.0)
        process.stdout.close()


class UnixLink(_StreamLink):
    """Connects to a server that is already running."""

    def __init__(self, path: str) -> None:
        super().__init__()
        self.path = os.path.expanduser(path)
        self._sock: socket.socket | None = None

    def open(self) -> None:
        import socket

        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.connect(self.path)
        except OSError as exc:
            sock.close()
            raise TransportError(f"no server is listening on {self.path}: {exc}") from exc
        self._sock = sock
        self._start_reading(lambda: sock.recv(65536))

    def send(self, payload: bytes, message: dict[str, Any]) -> None:
        assert self._sock is not None
        try:
            with self._write_lock:
                self._sock.sendall(payload + b"\n")
        except OSError as exc:
            raise TransportError(f"the server is gone: {exc}") from exc

    def close(self) -> None:
        import socket

        self._closing = True
        if self._sock is None:
            return
        try:
            self._sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(1.0)
        self._sock.close()


class MemoryLink(Link):
    """Talks to a server in the same process, without any I/O.

    Messages are still encoded and decoded, so that both sides behave exactly
    as they would over a wire and never share mutable objects.
    """

    def __init__(self, server: Server, *, principal: str = "in-process") -> None:
        self._server = server
        self._principal = principal
        self._outbox = Outbox(max_droppable=1024)
        self._thread: threading.Thread | None = None

    def open(self) -> None:
        from ..server.connection import Connection
        from ..transport.stdio import StreamSink

        self._sink = StreamSink(self._outbox)
        self._connection = Connection(
            self._server, name="memory", principal=self._principal, standalone=self._sink
        )
        self._thread = threading.Thread(target=self._deliver, name="hallway-client", daemon=True)
        self._thread.start()

    def _deliver(self) -> None:
        while True:
            payloads = self._outbox.take(None)
            if payloads is None:
                self.on_closed("the connection was closed")
                return
            for payload in payloads:
                self.on_message(payload)

    def send(self, payload: bytes, message: dict[str, Any]) -> None:
        if self._connection.closed:
            raise TransportError("the server is gone")
        self._connection.receive(payload, self._sink)

    def close(self) -> None:
        self._connection.close()
        self._outbox.close()
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(1.0)
