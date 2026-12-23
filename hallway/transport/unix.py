"""MCP over a Unix domain socket, for programs on the same phone.

The framing is that of stdio, one JSON message per line, which the
specification recommends for custom stream transports. Access is protected by
the file system: the socket file is only usable by the user that runs the
server, which on Android means only by the same app.
"""

from __future__ import annotations

import errno
import os
import socket
import stat
import struct

from .. import log
from ..errors import TransportError
from .base import Transport
from .framing import LineSplitter, Outbox
from .reactor import Acceptor, Channel, Reactor, close_channels
from .stdio import StreamSink, line_too_long

TYPE_CHECKING = False
if TYPE_CHECKING:
    from ..server.core import Server

_log = log.get("socket")

#: ``sun_path`` holds 108 bytes including the final zero (104 on macOS).
MAX_PATH_BYTES = 103


def peer_uid(sock: socket.socket) -> int | None:
    """The user id of the process at the other end, if the system tells."""
    option = getattr(socket, "SO_PEERCRED", None)
    if option is None:
        return None
    size = struct.calcsize("3i")
    _pid, uid, _gid = struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, option, size))
    return int(uid)


class UnixTransport(Transport):
    def __init__(
        self,
        path: str,
        *,
        legacy: bool = True,
        max_clients: int = 16,
    ) -> None:
        self.path = os.path.abspath(os.path.expanduser(path))
        self.name = f"unix:{self.path}"
        self._legacy = legacy
        self._max_clients = max_clients
        self._reactor = Reactor()  # replaced by the server's when it starts
        self._acceptor: Acceptor | None = None
        self._server: Server | None = None
        self._clients: set[_Client] = set()
        if len(os.fsencode(self.path)) > MAX_PATH_BYTES:
            raise TransportError(
                f"the socket path is too long ({len(os.fsencode(self.path))} bytes; the system "
                f"allows {MAX_PATH_BYTES}): {self.path}"
            )

    def endpoint(self) -> dict[str, str]:
        return {"type": "unix", "path": self.path}

    def start(self, server: Server) -> None:
        self._server = server
        listener = self._bind()
        self._reactor = server.reactor
        self._reactor.acquire()
        self._acceptor = Acceptor(self._reactor, listener, self._connected)
        _log.debug("listening on %s", self.path)

    def _bind(self) -> socket.socket:
        os.makedirs(os.path.dirname(self.path), mode=0o700, exist_ok=True)
        try:
            mode = os.lstat(self.path).st_mode
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISSOCK(mode):
                raise TransportError(f"{self.path} exists and is not a socket")
            if is_listening(self.path):
                raise TransportError(f"another server is already listening on {self.path}")
            os.unlink(self.path)  # left behind by a process that was killed
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        # Create the file without access for others from its first moment on.
        old_umask = os.umask(0o177)
        try:
            listener.bind(self.path)
        except OSError as exc:
            listener.close()
            if exc.errno in (errno.EPERM, errno.EACCES, errno.EOPNOTSUPP, errno.ENOTSUP):
                raise TransportError(
                    f"cannot create a socket at {self.path}: {exc.strerror}. Android's shared "
                    "storage does not support sockets; use a path in private storage"
                ) from exc
            raise TransportError(f"cannot listen on {self.path}: {exc}") from exc
        finally:
            os.umask(old_umask)
        listener.listen(16)
        return listener

    def stop_accepting(self) -> None:
        if self._acceptor is None:
            return
        acceptor, self._acceptor = self._acceptor, None
        acceptor.close()
        try:
            os.unlink(self.path)
        except OSError:
            pass

    def stop(self) -> None:
        self.stop_accepting()

        def finish() -> None:
            for client in list(self._clients):
                client.finish()

        self._reactor.run_and_wait(finish)
        close_channels(self._reactor, lambda: [c.channel for c in list(self._clients)])
        self._reactor.release()

    def _connected(self, sock: socket.socket) -> None:
        assert self._server is not None
        uid = peer_uid(sock)
        if uid is not None and uid not in (0, os.getuid()):
            _log.warning("refused a connection from user %d", uid)
            sock.close()
            return
        if len(self._clients) >= self._max_clients:
            _log.warning("refused a connection: %d clients are connected", len(self._clients))
            sock.close()
            return
        self._clients.add(_Client(self, self._server, sock, uid))


class _Client:
    def __init__(
        self, transport: UnixTransport, server: Server, sock: socket.socket, uid: int | None
    ) -> None:
        from ..server.connection import Connection

        self._transport = transport
        self._reactor = transport._reactor
        self._outbox = Outbox(wake=self._wake)
        self._sink = StreamSink(self._outbox)
        self._limit = server.limits.max_message_bytes
        self._lines = LineSplitter(self._limit)
        self._scheduled = False
        self._connection = Connection(
            server,
            name="unix",
            principal=f"uid:{uid}" if uid is not None else "local",
            standalone=self._sink,
            allow_legacy=transport._legacy,
        )
        self.channel = Channel(
            self._reactor, sock, on_data=self._data, on_close=self._gone, on_drain=self._flush
        )

    def _wake(self) -> None:
        # Many messages may be queued before the reactor gets to run.
        if not self._scheduled:
            self._scheduled = True
            self._reactor.call(self._flush)

    def _flush(self) -> None:
        self._scheduled = False
        # Leave messages in the outbox while the client is slow: only there
        # can they still be merged or dropped.
        if self.channel.backlog > Channel.HIGH_WATER:
            return
        payloads = self._outbox.take()
        if payloads:
            payloads.append(b"")
            self.channel.write(b"\n".join(payloads))

    def _data(self, data: bytes) -> None:
        for line in self._lines.feed(data):
            if line is None:
                self._connection.refuse(None, line_too_long(self._limit), self._sink)
            else:
                self._connection.receive(line, self._sink)

    def finish(self) -> None:
        self._outbox.close()
        payloads = self._outbox.take()
        if payloads:
            payloads.append(b"")
            self.channel.write(b"\n".join(payloads))
        self.channel.finish()

    def _gone(self) -> None:
        self._transport._clients.discard(self)
        self._outbox.close()
        self._connection.close()


def is_listening(path: str) -> bool:
    """Whether some process accepts connections on a socket file."""
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    probe.settimeout(1.0)
    try:
        probe.connect(path)
    except OSError:
        return False
    else:
        return True
    finally:
        probe.close()
