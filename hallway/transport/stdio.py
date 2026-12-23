"""The stdio transport: one client, which started this process.

This is how llama.cpp, desktop clients and most other hosts run a server.
"""

from __future__ import annotations

import os
import selectors
import sys
import threading

from .. import log
from ..errors import RpcError
from ..protocol import jsonrpc
from .base import Sink, Transport
from .framing import LineSplitter, Outbox

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Hashable

    from ..server.connection import Connection
    from ..server.core import Server

_log = log.get("stdio")

#: Stop reading requests while this much output is waiting to be read.
_MAX_BACKLOG = 16 * 1024 * 1024
_CHUNK = 64 * 1024


class StreamSink(Sink):
    """Sends every message of a connection through one outbox."""

    shared = True

    def __init__(self, outbox: Outbox) -> None:
        self.outbox = outbox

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
        return self.outbox.put(payload, key=key, droppable=droppable)


def line_too_long(limit: int) -> RpcError:
    return RpcError(
        jsonrpc.INVALID_REQUEST, f"Invalid Request: the message is larger than {limit} bytes"
    )


def claim_standard_streams() -> tuple[int, int]:
    """Take exclusive ownership of stdin and stdout. Works once per process.

    Returns private descriptors for both. Afterwards descriptor 1 leads to
    stderr and descriptor 0 to nothing, so a stray ``print`` in a plugin, or a
    child process that reads its input, cannot disturb the protocol.

    The transport does this when it starts. To protect the streams from modules
    that print while they are imported, a program can do it first::

        streams = claim_standard_streams()
        ...
        server.add_transport(StdioTransport(*streams))
    """
    private_in = os.dup(0)
    private_out = os.dup(1)
    null = os.open(os.devnull, os.O_RDWR)
    try:
        os.dup2(null, 0)
        try:
            os.dup2(2, 1)
        except OSError:  # started without stderr
            os.dup2(null, 1)
    finally:
        os.close(null)
    if sys.stdout is not None:
        try:
            # Text printed earlier may still be buffered. It has to go now that
            # it ends up on stderr, not before.
            sys.stdout.flush()
        except (OSError, ValueError):
            pass
    return private_in, private_out


class StdioTransport(Transport):
    name = "stdio"

    def __init__(
        self,
        input_fd: int | None = None,
        output_fd: int | None = None,
        *,
        legacy: bool = True,
        flush_seconds: float = 2.0,
    ) -> None:
        """Without descriptors, the process's own stdin and stdout are used."""
        self._in = input_fd
        self._out = output_fd
        self._legacy = legacy
        self._flush_seconds = flush_seconds
        self._server: Server | None = None
        self._connection: Connection | None = None
        self._outbox: Outbox | None = None
        self._reader: threading.Thread | None = None
        self._writer: threading.Thread | None = None
        self._wake: tuple[int, int] | None = None
        self._stopping = False

    def start(self, server: Server) -> None:
        from ..server.connection import Connection

        if self._in is None or self._out is None:
            self._in, self._out = claim_standard_streams()
        if os.isatty(self._in):
            _log.info("waiting for MCP messages on standard input (press Ctrl+C to stop)")
        self._server = server
        self._stopping = False
        self._outbox = Outbox()
        self._wake = os.pipe()
        self._connection = Connection(
            server,
            name="stdio",
            principal="stdio",
            standalone=StreamSink(self._outbox),
            allow_legacy=self._legacy,
        )
        self._writer = threading.Thread(target=self._write, name="hallway-stdout", daemon=True)
        self._reader = threading.Thread(target=self._read, name="hallway-stdin", daemon=True)
        self._writer.start()
        self._reader.start()

    def stop_accepting(self) -> None:
        self._stopping = True
        if self._wake is not None:
            os.write(self._wake[1], b"\0")

    def stop(self) -> None:
        self.stop_accepting()
        if self._outbox is not None:
            self._outbox.close()  # the writer still sends what is queued
        if self._writer is not None:
            self._writer.join(self._flush_seconds)
            if self._writer.is_alive():
                _log.warning("the client did not read the last messages")
        if self._reader is not None and self._reader is not threading.current_thread():
            self._reader.join(1.0)
        if self._wake is not None and not (self._reader and self._reader.is_alive()):
            for fd in self._wake:
                os.close(fd)
        self._wake = None
        if self._connection is not None:
            self._connection.close("the server stopped")

    def _read(self) -> None:
        server, connection, outbox = self._server, self._connection, self._outbox
        assert server is not None
        assert connection is not None
        assert outbox is not None
        assert self._in is not None
        assert self._wake is not None
        limit = server.limits.max_message_bytes
        lines = LineSplitter(limit)
        sink = connection.standalone
        # epoll refuses regular files, which "server < requests.jsonl" would
        # give us. poll accepts everything.
        selector = getattr(selectors, "PollSelector", selectors.SelectSelector)()
        selector.register(self._in, selectors.EVENT_READ)
        selector.register(self._wake[0], selectors.EVENT_READ)
        reason = "standard input was closed"
        try:
            while not self._stopping:
                outbox.wait_until_below(_MAX_BACKLOG)
                ready = {key.fd for key, _ in selector.select()}
                if self._in not in ready:
                    continue
                data = os.read(self._in, _CHUNK)
                if not data:
                    last = lines.finish()
                    if last:
                        connection.receive(last, sink)
                    break
                for line in lines.feed(data):
                    if line is None:
                        connection.refuse(None, line_too_long(limit), sink)
                    else:
                        connection.receive(line, sink)
        except OSError as exc:
            reason = f"standard input failed: {exc}"
        except Exception:
            _log.exception("the reader failed")
            reason = "an internal error"
        finally:
            selector.close()
        if not self._stopping:
            server.request_stop(reason)

    def _write(self) -> None:
        server, outbox, out = self._server, self._outbox, self._out
        assert server is not None
        assert outbox is not None
        assert out is not None
        while True:
            payloads = outbox.take(None)
            if payloads is None:
                return
            payloads.append(b"")
            data = memoryview(b"\n".join(payloads))
            del payloads
            try:
                while data:
                    data = data[os.write(out, data) :]
            except OSError as exc:
                outbox.close()
                outbox.take()  # nobody will read the rest
                if not self._stopping:
                    server.request_stop(f"standard output was closed: {exc}")
                return
