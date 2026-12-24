"""Stage 1: the stdio and Unix socket transports, with real processes."""

import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import unittest

from hallway import Limits, RpcError
from hallway.client import Client, ClientError
from hallway.errors import TransportError
from hallway.protocol import jsonrpc
from hallway.transport.base import Transport
from hallway.transport.reactor import Reactor
from hallway.transport.stdio import StdioTransport
from hallway.transport.unix import MAX_PATH_BYTES, UnixTransport

from .support import (
    INITIALIZED,
    ROOT,
    RawSocket,
    ServerCase,
    in_thread,
    initialize,
    legacy,
    modern,
    python_command,
    wait_until,
)

SERVER = """
import os, subprocess, sys, time
from hallway import Limits, Server
from hallway.transport.stdio import StdioTransport, claim_standard_streams

# Claiming the streams first protects them from everything that follows, such
# as output of modules that are imported before the server starts.
streams = claim_standard_streams() if "claim-early" in sys.argv else ()
print("stray output before the server starts")
server = Server("child", limits=Limits(drain_seconds=2, max_message_bytes=100_000))
server.add_transport(StdioTransport(*streams))

def noisy(ctx, params):
    print("stray output from Python")
    os.write(1, b"stray output through descriptor 1\\n")
    subprocess.run(["sh", "-c", "echo stray output from a child; cat"], check=True)
    return {"done": True}

def slow(ctx, params):
    time.sleep(params.get("seconds", 0.3))
    return {"slept": True}

def stubborn(ctx, params):
    time.sleep(60)

server.method("x/noisy", noisy)
server.method("x/slow", slow)
server.method("x/stubborn", stubborn)

def hear(name):
    print("heard", name, file=sys.stderr, flush=True)
    return name == "SIGHUP"

options = {"on_signal": hear} if "hear" in sys.argv else {}
sys.exit(server.run(reload_on_hangup="reload" in sys.argv, **options))
"""


class Stdio(ServerCase):
    def spawn(self, *arguments, unbuffered=False):
        # The tests must not depend on how the machine is set up.
        env = {key: value for key, value in os.environ.items() if key != "PYTHONUNBUFFERED"}
        if unbuffered:
            env["PYTHONUNBUFFERED"] = "1"
        process = subprocess.Popen(
            [*python_command(SERVER), *arguments],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )

        def cleanup():
            process.kill()
            process.wait()
            for stream in (process.stdin, process.stdout, process.stderr):
                stream.close()

        self.addCleanup(cleanup)
        return process

    def ask(self, process, message):
        process.stdin.write(json.dumps(message).encode() + b"\n")
        process.stdin.flush()
        return json.loads(process.stdout.readline())

    def test_stray_output_goes_to_stderr(self):
        for arguments, unbuffered in (((), False), (("claim-early",), True)):
            with self.subTest(arguments=arguments):
                process = self.spawn(*arguments, unbuffered=unbuffered)
                self.assertEqual(self.ask(process, initialize())["id"], 1)
                self.assertEqual(self.ask(process, legacy(2, "x/noisy"))["result"], {"done": True})
                output, errors = process.communicate(timeout=10)
                self.assertEqual(output, b"")
                self.assertEqual(errors.count(b"stray output"), 4, errors)
                self.assertEqual(process.returncode, 0)

    def test_requests_from_a_file(self):
        messages = [initialize(1), legacy(2, "x/slow"), legacy(3, "ping")]
        path = os.path.join(self.tempdir(), "in.jsonl")
        with open(path, "w") as file:
            file.write("\n".join(json.dumps(message) for message in messages))  # no final newline
        with open(path) as file:
            command = [*python_command(SERVER), "claim-early"]
            done = subprocess.run(command, stdin=file, capture_output=True, timeout=20)
        replies = {json.loads(line)["id"] for line in done.stdout.splitlines()}
        self.assertEqual(replies, {1, 2, 3})  # the slow one was waited for
        self.assertEqual(done.returncode, 0)

    def test_oversized_message(self):
        process = self.spawn()
        reply = self.ask(process, {"junk": "x" * 200_000})
        self.assertEqual(reply["error"]["code"], jsonrpc.INVALID_REQUEST)
        self.assertIn("larger than 100000 bytes", reply["error"]["message"])
        self.assertEqual(self.ask(process, legacy(1, "ping"))["result"], {})

    def test_termination_signals(self):
        for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            with self.subTest(number=number):
                process = self.spawn()
                self.ask(process, initialize())
                process.send_signal(number)
                self.assertEqual(process.wait(10), 0)

    def test_signal_that_the_main_thread_does_not_see(self):
        """The system may deliver a signal to any thread."""
        code = """
import signal, sys, threading, time
from hallway import Server

server = Server()

def interrupt():
    server.lifecycle.wait_for("running")
    time.sleep(0.2)  # the main thread is waiting for signals by now
    signal.pthread_kill(threading.get_ident(), signal.SIGTERM)

threading.Thread(target=interrupt, daemon=True).start()
sys.exit(server.run())
"""
        done = subprocess.run(python_command(code), capture_output=True, timeout=10)
        self.assertEqual((done.returncode, done.stderr), (0, b""))

    def test_second_signal_exits_at_once(self):
        process = self.spawn()
        self.ask(process, initialize())
        process.stdin.write(json.dumps(legacy(2, "x/stubborn")).encode() + b"\n")
        process.stdin.flush()
        time.sleep(0.2)
        process.send_signal(signal.SIGTERM)
        time.sleep(0.2)
        started = time.monotonic()
        process.send_signal(signal.SIGTERM)
        self.assertEqual(process.wait(5), 128 + signal.SIGTERM)
        self.assertLess(time.monotonic() - started, 1.0)

    def test_hangup_can_restart(self):
        process = self.spawn("reload")
        self.ask(process, initialize())
        process.send_signal(signal.SIGHUP)
        self.assertIn(b"restarting", process.stderr.readline() + process.stderr.readline())
        self.assertEqual(self.ask(process, legacy(2, "x/slow", {"seconds": 0}))["id"], 2)

    def test_the_program_can_handle_signals(self):
        process = self.spawn("hear")
        self.ask(process, initialize())
        self.assertIn(b"stray output", process.stderr.readline())
        process.send_signal(signal.SIGHUP)
        self.assertEqual(process.stderr.readline(), b"heard SIGHUP\n")
        self.assertEqual(self.ask(process, legacy(2, "x/slow", {"seconds": 0}))["id"], 2)
        process.send_signal(signal.SIGTERM)
        self.assertEqual(process.stderr.readline(), b"heard SIGTERM\n")
        self.assertEqual(process.wait(10), 0)

    def test_client_that_stops_reading_output(self):
        process = self.spawn()
        self.ask(process, initialize())
        process.stdout.close()
        process.stdin.write(json.dumps(legacy(2, "ping")).encode() + b"\n")
        process.stdin.flush()
        self.assertEqual(process.wait(10), 0)

    def test_client_class(self):
        command = [*python_command(SERVER), "claim-early"]
        with Client.stdio(command, stderr=subprocess.DEVNULL, timeout=10) as client:
            self.assertEqual(client.server_info["name"], "child")
            self.assertTrue(client.request("x/slow")["slept"])
            process = client._link.process
        self.assertEqual(process.returncode, 0)

    def test_client_notices_a_crash(self):
        command = [*python_command(SERVER), "claim-early"]
        with Client.stdio(command, stderr=subprocess.DEVNULL, timeout=10) as client:
            threading.Timer(0.1, client._link.process.kill).start()
            with self.assertRaisesRegex(ClientError, "closed the connection"):
                client.request("x/stubborn")

    def test_client_with_a_wrong_command(self):
        with self.assertRaisesRegex(TransportError, "cannot start"):
            Client.stdio(["/nonexistent/server"]).connect()
        with self.assertRaises(ClientError):
            Client.stdio([sys.executable, "-c", "pass"], timeout=5).connect()

    def test_client_before_and_after_the_connection(self):
        client = Client.stdio(python_command(SERVER))
        for action in (client.ping, lambda: client.listen(tools=True)):
            with self.assertRaisesRegex(ClientError, "not connected"):
                action()
        with client:
            client.ping()
            with self.assertRaisesRegex(ClientError, "connected already"):
                client.connect()
        with self.assertRaisesRegex(ClientError, "was closed"):
            client.connect()

    def test_client_talks_to_an_old_server(self):
        old = """
import json, sys
for line in sys.stdin:
    message = json.loads(line)
    if "id" not in message:
        continue
    if message["method"] == "initialize":
        result = {"protocolVersion": "2024-11-05", "capabilities": {}, "serverInfo": {"name": "old", "version": "1"}}
        reply = {"result": result}
    elif message["method"] == "ping":
        reply = {"result": {}}
    else:
        reply = {"error": {"code": -32601, "message": "Method not found"}}
    print(json.dumps({"jsonrpc": "2.0", "id": message["id"], **reply}), flush=True)
"""
        with Client.stdio([sys.executable, "-c", old], timeout=10) as client:
            self.assertEqual(client.protocol_version, "2024-11-05")
            client.ping()

    def test_messages_that_arrive_while_the_server_starts(self):
        """They are answered in order, once everything is ready."""

        class SlowTransport(Transport):
            def start(self, server):
                time.sleep(0.2)

        inward, client_out = os.pipe()
        client_in, outward = os.pipe()
        self.addCleanup(os.close, client_in)
        with open(client_out, "wb") as stream:
            for message in (initialize(1), INITIALIZED, legacy(2, "x/echo"), legacy(3, "ping")):
                stream.write(json.dumps(message).encode() + b"\n")
            stream.flush()
            server = self.server(StdioTransport(inward, outward), SlowTransport(), start=False)
            server.method("x/echo", lambda ctx, params: {"ready": server.state == "running"})
            server.start()
            with open(client_in, "rb", closefd=False) as answers:
                received = [json.loads(answers.readline()) for _ in range(3)]
        # Only the ping may overtake the request that needs the worker pool.
        self.assertEqual([answer["id"] for answer in received], [1, 3, 2])
        self.assertEqual(received[2]["result"], {"ready": True})

    def test_pipes_given_as_descriptors(self):
        their_in, our_out = os.pipe()
        our_in, their_out = os.pipe()
        server = self.server(StdioTransport(their_in, their_out))
        os.write(our_out, json.dumps(modern(1, "server/discover")).encode() + b"\n")
        self.assertEqual(json.loads(os.read(our_in, 65536))["id"], 1)
        os.close(our_out)
        self.assertTrue(server.wait(5))
        for descriptor in (their_in, our_in, their_out):
            os.close(descriptor)


@unittest.skipUnless(hasattr(socket, "AF_UNIX"), "needs Unix sockets")
class UnixSockets(ServerCase):
    def setUp(self):
        super().setUp()
        self.path = os.path.join(self.tempdir(), "server.sock")

    def raw(self):
        raw = RawSocket(self.path, socket.AF_UNIX)
        self.addCleanup(raw.close)
        return raw

    def test_several_clients(self):
        server = self.server(UnixTransport(self.path))
        clients = [self.raw() for _ in range(3)]
        for number, raw in enumerate(clients):
            raw.send(json.dumps(initialize(number)) + "\n")
        for number, raw in enumerate(clients):
            self.assertEqual(raw.read_line()["id"], number)
        self.assertEqual(len(server.connections), 3)
        clients[0].close()
        wait_until(lambda: len(server.connections) == 2)

    def test_file_is_private_and_removed(self):
        server = self.server(UnixTransport(self.path))
        self.assertEqual(os.stat(self.path).st_mode & 0o777, 0o600)
        server.stop()
        self.assertFalse(os.path.exists(self.path))

    def test_stale_socket_is_replaced(self):
        stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        stale.bind(self.path)
        stale.close()
        self.server(UnixTransport(self.path))
        self.raw().send(b"\n")

    def test_never_replaces_something_else(self):
        self.server(UnixTransport(self.path))
        with self.assertRaisesRegex(TransportError, "already listening"):
            self.server(UnixTransport(self.path))
        other = os.path.join(self.tempdir(), "file")
        with open(other, "w") as file:
            file.write("precious")
        with self.assertRaisesRegex(TransportError, "not a socket"):
            self.server(UnixTransport(other))
        with open(other) as file:
            self.assertEqual(file.read(), "precious")

    def test_long_path(self):
        with self.assertRaisesRegex(TransportError, "too long"):
            UnixTransport("/x" * MAX_PATH_BYTES)

    def test_too_many_clients(self):
        self.server(UnixTransport(self.path, max_clients=1))
        first = self.raw()
        first.send(json.dumps(initialize()) + "\n")
        first.read_line()
        self.assertEqual(self.raw().read_all(), b"")

    def test_oversized_message(self):
        self.server(UnixTransport(self.path), limits=Limits(max_message_bytes=1000))
        raw = self.raw()
        raw.send(b"x" * 5000 + b"\n" + json.dumps(legacy(1, "ping")).encode() + b"\n")
        self.assertIn("larger than", raw.read_line()["error"]["message"])
        self.assertEqual(raw.read_line()["result"], {})

    def test_disconnect_cancels(self):
        server = self.server(UnixTransport(self.path))
        started, stopped = threading.Event(), threading.Event()

        def run(ctx, params):
            started.set()
            ctx.cancel.wait(10)
            stopped.set()
            return {}

        server.method("x/run", run)
        raw = self.raw()
        raw.send(json.dumps(modern(1, "x/run")) + "\n")
        started.wait(5)
        raw.close()
        self.assertTrue(stopped.wait(5))

    def test_large_output_to_a_slow_reader(self):
        server = self.server(UnixTransport(self.path))
        blob = "x" * 5_000_000
        server.method("x/big", lambda ctx, params: {"blob": blob})
        raw = self.raw()
        raw.send(json.dumps(modern(1, "x/big")) + "\n")
        wait_until(lambda: not server._running)
        stopping = threading.Thread(target=server.stop)
        time.sleep(0.05)
        stopping.start()  # must not cut off the response
        self.assertEqual(raw.read_line()["result"]["blob"], blob)
        stopping.join(10)

    def test_slow_reader_gets_merged_notifications(self):
        server = self.server(UnixTransport(self.path))
        server.hub.offer("resource_updates")
        raw = self.raw()
        request = modern(
            1, "subscriptions/listen", {"notifications": {"resourceSubscriptions": ["file:///d"]}}
        )
        raw.send(json.dumps(request) + "\n")
        raw.read_line()
        for number in range(20_000):
            server.hub.resource_updated(f"file:///d/{number % 50}")
        time.sleep(0.1)
        client = next(iter(server.transports[0]._clients))
        self.assertLess(client.channel.backlog + client._outbox.pending_bytes, 1_000_000)

    def test_client_class(self):
        server = self.server(UnixTransport(self.path))
        with Client.unix(self.path, timeout=10) as client:
            self.assertEqual(client.server_info["name"], "test-server")
            server.stop()
            with self.assertRaises(ClientError):
                client.ping()
        with self.assertRaisesRegex(TransportError, "no server is listening"):
            Client.unix(self.path).connect()

    def test_running_out_of_descriptors(self):
        """The server must neither spin nor stop accepting for good."""
        code = """
import os, resource, socket, sys, threading, time
from hallway import Server, log
from hallway.client import Client
from hallway.transport.reactor import Acceptor
from hallway.transport.unix import UnixTransport

Acceptor.RETRY_SECONDS = 0.2
messages = []
log.configure("warning", lambda *entry: messages.append(entry))
server = Server()
server.add_transport(UnixTransport(sys.argv[1]))
server.start()
probe = socket.socket(socket.AF_UNIX)
resource.setrlimit(resource.RLIMIT_NOFILE, (64, 64))
hoard = []
try:
    while True:
        hoard.append(os.dup(0))
except OSError:
    pass
probe.connect(sys.argv[1])
before = time.process_time()
time.sleep(0.7)
assert time.process_time() - before < 0.2, "busy loop"
assert 2 <= len(messages) <= 6, messages
for descriptor in hoard:
    os.close(descriptor)
probe.settimeout(5)
probe.sendall(b"x\\n")
assert probe.recv(1000).startswith(b"{")
server.stop()
"""
        done = subprocess.run(
            [*python_command(code), self.path], capture_output=True, text=True, timeout=30
        )
        self.assertEqual((done.returncode, done.stderr), (0, ""))


class SharedLoop(unittest.TestCase):
    def test_quick_hand_over(self):
        """The thread may be needed again while it is just ending."""
        reactor = Reactor()
        ran = []
        problems = []
        hook, threading.excepthook = threading.excepthook, problems.append
        self.addCleanup(setattr, threading, "excepthook", hook)

        def use():
            for _ in range(200):
                reactor.acquire()
                reactor.call(ran.append, 1)
                reactor.release()

        for user in [in_thread(use) for _ in range(3)]:
            user()
        self.assertEqual((len(ran), problems), (600, []))

    def test_released_by_its_own_thread(self):
        reactor = Reactor()
        reactor.acquire()
        reactor.call(reactor.release)
        reactor.acquire()  # either before or after that; both must work
        self.assertTrue(reactor.run_and_wait(lambda: None))
        reactor.release()


class ImportCost(unittest.TestCase):
    def test_heavy_modules_are_not_loaded(self):
        """Keeps start-up fast on a phone. See docs/01-foundation.md."""
        code = """
import json
from hallway import Server
from hallway.transport.stdio import StdioTransport
from hallway.transport.unix import UnixTransport
from hallway.transport.http import HttpTransport
import os
server = Server()
server.add_transport(HttpTransport(port=0, token="x" * 20))
server.start(); server.stop()
heavy = ("asyncio", "logging", "http", "concurrent.futures", "inspect", "dataclasses", "typing",
         "hashlib", "ssl", "email", "subprocess", "urllib")
print(json.dumps([name for name in heavy if name in sys.modules]))
"""
        done = subprocess.run(
            [sys.executable, "-S", *python_command(code)[1:]],
            capture_output=True,
            text=True,
            timeout=30,
            cwd=ROOT,
        )
        self.assertEqual(done.stdout.strip(), "[]", done.stderr)


class ServerErrors(ServerCase):
    def test_rpc_errors_reach_the_caller(self):
        client = self.client(self.server())
        with self.assertRaises(RpcError) as caught:
            client.request("x/unknown")
        self.assertEqual(caught.exception.code, jsonrpc.METHOD_NOT_FOUND)


if __name__ == "__main__":
    unittest.main()
