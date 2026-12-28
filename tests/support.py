"""Helpers shared by the tests. Standard library only, so they run on a phone."""

from __future__ import annotations

import contextlib
import json
import os
import random
import shutil
import socket
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from hallway import Limits, Server, log
from hallway.client import Client
from hallway.device import termux
from hallway.protocol import versions

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
#: Android has no /bin/sh. Sessions of Termux find it anyway, but tests may run outside of them.
SHELL = shutil.which("sh") or "/bin/sh"
TOKEN = "test-token-1234"

MODERN_META = {
    versions.META_PROTOCOL_VERSION: versions.LATEST_MODERN,
    versions.META_CLIENT_CAPABILITIES: {},
    versions.META_CLIENT_INFO: {"name": "tests", "version": "1"},
}


def modern(request_id, method, params=None, **meta):
    """A modern request. ``meta`` keys are added under the MCP prefix."""
    extra = {versions.META_PREFIX + key: value for key, value in meta.items()}
    body = {**(params or {}), "_meta": {**MODERN_META, **extra}}
    return {"jsonrpc": "2.0", "id": request_id, "method": method, "params": body}


def legacy(request_id, method, params=None):
    message = {"jsonrpc": "2.0", "id": request_id, "method": method}
    if params is not None:
        message["params"] = params
    return message


def initialize(request_id=1, version="2024-11-05", capabilities=None):
    return legacy(
        request_id,
        "initialize",
        {
            "protocolVersion": version,
            "capabilities": capabilities or {},
            "clientInfo": {"name": "tests", "version": "1"},
        },
    )


INITIALIZED = {"jsonrpc": "2.0", "method": "notifications/initialized"}


def wait_until(condition, timeout=5.0, what="the condition"):
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {what}")
        time.sleep(0.005)


class ServerCase(unittest.TestCase):
    """Collects log output and cleans up servers, clients and directories."""

    def setUp(self):
        self.log = []
        log.configure("debug", lambda *entry: self.log.append(entry))
        self.addCleanup(log.reset)

    def server(self, *transports, start=True, limits=None, **options):
        server = Server("test-server", "9.9", limits=limits or Limits(), **options)
        for transport in transports:
            server.add_transport(transport)
        self.addCleanup(server.stop, grace=0.1)
        if start:
            server.start()
        return server

    def client(self, server, **options):
        client = Client.in_process(server, timeout=10, **options).connect()
        self.addCleanup(client.close)
        return client

    def tempdir(self):
        path = tempfile.mkdtemp(prefix="hallway-test-")
        self.addCleanup(shutil.rmtree, path, ignore_errors=True)
        return path

    def assertLogged(self, fragment, level=None, seconds=2.0):
        """Another thread may be about to log it, so this waits a little."""
        patience = time.monotonic() + seconds
        while True:
            for entry_level, _component, message in list(self.log):
                if fragment in message and level in (None, entry_level):
                    return
            if time.monotonic() > patience:
                break
            time.sleep(0.01)
        entries = "\n".join(" ".join(entry) for entry in self.log)
        self.fail(f"nothing logged contains {fragment!r}:\n{entries}")

    def assertNothingLoggedAbove(self, level="warning"):
        bad = [e for e in self.log if log.LEVELS[e[0]] >= log.LEVELS[level]]
        self.assertEqual(bad, [])


class RawSocket:
    """A plain socket, for sending exactly the bytes a test wants to send."""

    def __init__(self, address, family=socket.AF_INET, timeout=5.0):
        self.sock = socket.socket(family, socket.SOCK_STREAM)
        self.sock.settimeout(timeout)
        self.sock.connect(address)
        self.buffer = b""

    def send(self, data):
        self.sock.sendall(data if isinstance(data, bytes) else data.encode())

    def read_until(self, marker):
        while marker not in self.buffer:
            data = self.sock.recv(65536)
            if not data:
                raise EOFError(f"connection closed; received so far: {self.buffer!r}")
            self.buffer += data
        end = self.buffer.index(marker) + len(marker)
        piece, self.buffer = self.buffer[:end], self.buffer[end:]
        return piece

    def read_exactly(self, count):
        while len(self.buffer) < count:
            data = self.sock.recv(65536)
            if not data:
                raise EOFError
            self.buffer += data
        piece, self.buffer = self.buffer[:count], self.buffer[count:]
        return piece

    def read_all(self):
        with contextlib.suppress(ConnectionResetError):
            while True:
                data = self.sock.recv(65536)
                if not data:
                    break
                self.buffer += data
        piece, self.buffer = self.buffer, b""
        return piece

    def read_line(self):
        return json.loads(self.read_until(b"\n"))

    def close(self):
        self.sock.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


class HttpReply:
    def __init__(self, status, headers, body):
        self.status = status
        self.headers = headers
        self.body = body

    @property
    def json(self):
        return json.loads(self.body)

    @property
    def events(self):
        """The JSON payloads of an event stream."""
        found = []
        for block in self.body.decode().split("\n\n"):
            data = [line[6:] for line in block.split("\n") if line.startswith("data: ")]
            if data:
                found.append(json.loads("\n".join(data)))
        return found


def read_reply(raw):
    """Read one HTTP response from a :class:`RawSocket`."""
    head = raw.read_until(b"\r\n\r\n").decode("latin-1").split("\r\n")
    status = int(head[0].split(" ")[1])
    headers = {}
    for line in head[1:]:
        if line:
            name, _, value = line.partition(":")
            headers[name.strip().lower()] = value.strip()
    if headers.get("transfer-encoding") == "chunked":
        body = b""
        while True:
            size = int(raw.read_until(b"\r\n"), 16)
            piece = raw.read_exactly(size + 2)[:-2]
            if not size:
                break
            body += piece
    elif "content-length" in headers:
        body = raw.read_exactly(int(headers["content-length"]))
    elif status in (204, 100):
        body = b""
    else:
        body = raw.read_all()
    return HttpReply(status, headers, body)


def http_bytes(message, headers=None, *, method="POST", path="/mcp", mirror=True):
    """The bytes of an HTTP request carrying ``message``."""
    body = message if isinstance(message, bytes) else json.dumps(message).encode()
    if message is None:
        body = b""
    fields = {
        "Host": "127.0.0.1",
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "Authorization": f"Bearer {TOKEN}",
        "Content-Length": str(len(body)),
    }
    if mirror and isinstance(message, dict):
        params = message.get("params") or {}
        version = (params.get("_meta") or {}).get(versions.META_PROTOCOL_VERSION)
        if version is not None:
            fields["MCP-Protocol-Version"] = version
            fields["Mcp-Method"] = message["method"]
            name = params.get("uri" if message["method"] == "resources/read" else "name")
            if name is not None:
                fields["Mcp-Name"] = name
    fields.update(headers or {})
    lines = [f"{method} {path} HTTP/1.1"]
    lines += [f"{name}: {value}" for name, value in fields.items() if value is not None]
    return "\r\n".join(lines).encode("latin-1") + b"\r\n\r\n" + body


def post(transport, message, headers=None, **options):
    """Send one HTTP request on its own connection and read the response."""
    with RawSocket(("127.0.0.1", transport.port)) as raw:
        raw.send(http_bytes(message, headers, **options))
        return read_reply(raw)


def in_thread(function, *args):
    """Run a function on another thread. Returns a callable for its result."""
    outcome = {}

    def run():
        try:
            outcome["value"] = function(*args)
        except BaseException as exc:
            outcome["error"] = exc

    thread = threading.Thread(target=run, daemon=True)
    thread.start()

    def result(timeout=10.0):
        thread.join(timeout)
        if thread.is_alive():
            raise AssertionError("the thread did not finish")
        if "error" in outcome:
            raise outcome["error"]
        return outcome["value"]

    return result


def pretend_programs(case, **scripts):
    """Put shell scripts into the PATH until the test ends. Returns their folder.

    ``termux_toast='echo "$@"'`` is the program ``termux-toast``.
    """
    folder = case.tempdir()
    for name, script in scripts.items():
        path = os.path.join(folder, name.replace("_", "-"))
        with open(path, "w", encoding="utf-8") as file:
            file.write(f"#!{SHELL}\n{script}\n")
        os.chmod(path, 0o755)
    paths = f"{folder}{os.pathsep}{os.environ['PATH']}"
    change = mock.patch.dict(os.environ, {"PATH": paths, "TMPDIR": folder})
    change.start()
    case.addCleanup(change.stop)
    case.addCleanup(termux.forget_silence)
    return folder


def age(folder):
    """Let everything in a folder be old, so that it is no news for who begins to listen."""
    paths = [
        os.path.join(where, name)
        for where, folders, files in os.walk(folder)
        for name in (*folders, *files)
    ]
    for path in (*paths, folder):
        os.utime(path, (1_700_000_000, 1_700_000_000), follow_symlinks=False)


def free_port():
    """A port on which nothing else listens at the moment.

    It is below those that the system gives to connections. Tests that run at the
    same time make a lot of them, and one could get this port before it is used.
    """
    while True:
        port = random.randrange(20_000, 32_000)
        try:
            with socket.create_server(("127.0.0.1", port)):
                return port
        except OSError:
            pass  # taken


def python_command(code):
    """A command that runs ``code`` with the package importable."""
    prelude = f"import sys; sys.path.insert(0, {ROOT!r})\n"
    return [sys.executable, "-c", prelude + code]
