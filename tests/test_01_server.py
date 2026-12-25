"""Stage 1: cancellation, the thread pool, the life cycle and dispatch."""

import json
import threading
import time
import unittest
from unittest import mock

from hallway import ConfigError, LifecycleError, Limits, RpcError, Server
from hallway.client import Client, ClientError
from hallway.errors import InputRequired, RequestCancelled, TransportError
from hallway.protocol import jsonrpc, versions
from hallway.server import lifecycle
from hallway.server.cancel import CancelToken
from hallway.server.connection import Connection
from hallway.server.core import HEAVY, INLINE, Feature
from hallway.server.pool import WorkerPool
from hallway.transport.framing import Outbox
from hallway.transport.stdio import StreamSink

from .support import INITIALIZED, ServerCase, in_thread, initialize, legacy, modern, wait_until


class Cancellation(unittest.TestCase):
    def test_callbacks_run_once(self):
        token, calls = CancelToken(), []
        token.on_cancel(lambda: calls.append(1))
        self.assertTrue(token.cancel("why"))
        self.assertFalse(token.cancel("again"))
        self.assertEqual((calls, token.reason), ([1], "why"))

    def test_late_and_removed_callbacks(self):
        token, calls = CancelToken(), []
        remove = token.on_cancel(lambda: calls.append("removed"))
        remove()
        remove()
        token.cancel()
        token.on_cancel(lambda: calls.append("late"))
        self.assertEqual(calls, ["late"])

    def test_waiting(self):
        token = CancelToken()
        self.assertFalse(token.wait(0.01))
        token.raise_if_cancelled()
        threading.Timer(0.02, token.cancel).start()
        self.assertTrue(token.wait(5))
        with self.assertRaises(RequestCancelled):
            token.raise_if_cancelled()


class Pool(unittest.TestCase):
    def pool(self, **options):
        pool = WorkerPool(**options)
        pool.open()
        self.addCleanup(pool.close)
        return pool

    def test_heavy_work_cannot_block_light_work(self):
        pool = self.pool(light=1, heavy=2)
        release, done, lock = threading.Event(), threading.Event(), threading.Lock()
        running, peak = 0, 0

        def heavy():
            nonlocal running, peak
            with lock:
                running += 1
                peak = max(peak, running)
            release.wait()
            with lock:
                running -= 1

        for _ in range(10):
            self.assertTrue(pool.submit(heavy, lane="heavy"))
        self.assertTrue(pool.submit(done.set))
        self.assertTrue(done.wait(5))
        wait_until(lambda: pool.stats()["heavy_running"] == 2)
        release.set()
        wait_until(lambda: pool.stats()["running"] == 0 and pool.stats()["queued"] == 0)
        self.assertEqual(peak, 2)

    def test_every_task_runs_exactly_once(self):
        pool = self.pool(light=3, heavy=3, max_queue=1000)
        lock, seen = threading.Lock(), []

        def task(number):
            def run():
                with lock:
                    seen.append(number)

            return run

        lanes = ("light", "heavy", "background")
        for number in range(500):
            self.assertTrue(pool.submit(task(number), lane=lanes[number % 3]))
        wait_until(lambda: len(seen) == 500)
        self.assertEqual(sorted(seen), list(range(500)))

    def test_queue_limit(self):
        pool = self.pool(light=1, heavy=1, max_queue=2)
        started, release = threading.Event(), threading.Event()
        pool.submit(lambda: (started.set(), release.wait()), lane="heavy")
        started.wait(5)
        self.assertEqual([pool.submit(release.wait, lane="heavy") for _ in range(3)], [1, 1, 0])
        release.set()

    def test_idle_threads_exit(self):
        pool = self.pool(idle_seconds=0.05)
        pool.submit(lambda: None)
        wait_until(lambda: pool.stats()["threads"] == 0)
        done = threading.Event()
        pool.submit(done.set)
        self.assertTrue(done.wait(5))

    def test_changing_the_heavy_limit(self):
        pool = self.pool(light=1, heavy=1)
        release = threading.Event()
        for _ in range(3):
            pool.submit(release.wait, lane="heavy")
        wait_until(lambda: pool.stats()["heavy_running"] == 1)
        pool.set_heavy_limit(3)
        wait_until(lambda: pool.stats()["heavy_running"] == 3)
        release.set()

    def test_the_background_has_threads_of_its_own(self):
        """Handlers of events keep nobody from calling a tool, and the other way round."""
        for busy, free in (("background", "heavy"), ("heavy", "background")):
            with self.subTest(busy):
                pool = self.pool(light=1, heavy=2, background=2)
                release, done = threading.Event(), threading.Event()
                for _ in range(5):
                    pool.submit(release.wait, lane=busy)
                pool.submit(done.set, lane=free)
                self.assertTrue(done.wait(5))
                wait_until(lambda: pool.stats()["running"] == 2)
                self.assertEqual(pool.stats()["queued"], 3)
                pool.set_heavy_limit(1)  # which also counts for the background
                release.set()
                wait_until(lambda: pool.stats()["queued"] == 0)

    def test_without_threads(self):
        """A task that nobody can do must not wait for ever."""
        pool = self.pool()
        with mock.patch("threading.Thread.start", side_effect=RuntimeError("no more threads")):
            self.assertFalse(pool.submit(lambda: None))
        self.assertEqual(pool.stats()["queued"], 0)
        done = threading.Event()
        self.assertTrue(pool.submit(done.set))
        self.assertTrue(done.wait(5))

    def test_failing_tasks_do_no_harm(self):
        pool = self.pool()
        pool.submit(lambda: 1 / 0)
        done = threading.Event()
        pool.submit(done.set)
        self.assertTrue(done.wait(5))

    def test_close_reports_stuck_tasks(self):
        pool = self.pool()
        release = threading.Event()
        started = threading.Event()
        pool.submit(lambda: (started.set(), release.wait()))
        started.wait(5)
        self.assertFalse(pool.close(timeout=0.05))
        self.assertFalse(pool.submit(lambda: None))
        release.set()
        self.assertTrue(pool.close(timeout=5))


class Part(Feature):
    """A feature that records when it is started and stopped."""

    def __init__(self, name, events, fail=False):
        self.name, self.events, self.fail = name, events, fail

    def start(self):
        if self.fail:
            raise RuntimeError(f"{self.name} is broken")
        self.events.append(f"+{self.name}")

    def stop(self):
        self.events.append(f"-{self.name}")


class LifeCycle(ServerCase):
    def test_transitions(self):
        states = []
        server = self.server(start=False)
        server.lifecycle.on_change(states.append)
        server.start()
        with self.assertRaises(LifecycleError):
            server.start()
        server.restart()
        server.stop()
        server.stop()
        server.start()
        server.stop()
        restart = ["draining", "starting", "running"]
        run = ["starting", "running"]
        stop = ["draining", "stopped"]
        self.assertEqual(states, run + restart + stop + run + stop)
        with self.assertRaises(LifecycleError):
            server.restart()

    def test_order_of_parts(self):
        events, server = [], self.server(start=False)
        server.mount(Part("a", events))
        server.mount(Part("b", events))
        server.start()
        server.restart()
        server.stop()
        cycle = ["+a", "+b", "-b", "-a"]
        self.assertEqual(events, cycle * 2)

    def test_failed_start_is_rolled_back(self):
        events, server = [], self.server(start=False)
        broken = Part("b", events, fail=True)
        server.mount(Part("a", events))
        server.mount(broken)
        with self.assertRaisesRegex(RuntimeError, "b is broken"):
            server.start()
        self.assertEqual(events, ["+a", "-a"])
        self.assertEqual(server.state, lifecycle.FAILED)
        broken.fail = False
        server.start()
        self.assertEqual(server.state, lifecycle.RUNNING)

    def test_failed_restart_stops_the_server(self):
        events, server = [], self.server(start=False)
        part = server.mount(Part("a", events))
        server.start()
        client = self.client(server)
        part.fail = True
        with self.assertRaises(RuntimeError):
            server.restart()
        self.assertEqual(server.state, lifecycle.FAILED)
        with self.assertRaises(ClientError):
            client.ping()

    def test_requests_during_a_restart_are_answered_afterwards(self):
        server = self.server(start=False)
        entered, release = threading.Event(), threading.Event()

        class Slow(Feature):
            starts = 0

            def start(self):
                self.starts += 1
                if self.starts == 2:
                    entered.set()
                    release.wait(5)

        server.mount(Slow())
        server.method("x/work", lambda ctx, params: {"done": True})
        server.start()
        client = self.client(server, protocol="legacy")
        restarting = threading.Thread(target=server.restart)
        restarting.start()
        self.assertTrue(entered.wait(5))
        answers = []
        asking = threading.Thread(target=lambda: answers.append(client.request("x/work")))
        asking.start()
        client.ping()  # needs nothing that has to be started
        time.sleep(0.05)
        self.assertEqual(answers, [])
        release.set()
        asking.join(5)
        restarting.join(5)
        self.assertEqual(answers, [{"done": True}])  # and the legacy session survived

    def test_stop_waits_for_running_requests(self):
        server = self.server()
        started = threading.Event()

        def work(ctx, params):
            started.set()
            time.sleep(0.1)
            return {"done": True}

        server.method("x/work", work)
        client = self.client(server)
        answers = []
        thread = threading.Thread(target=lambda: answers.append(client.request("x/work")))
        thread.start()
        started.wait(5)
        server.stop()
        thread.join(5)
        self.assertTrue(answers[0]["done"])

    def test_stop_cancels_what_does_not_finish(self):
        server = self.server()
        started, reasons = threading.Event(), []

        def work(ctx, params):
            started.set()
            ctx.cancel.wait(30)
            reasons.append(ctx.cancel.reason)
            ctx.cancel.raise_if_cancelled()

        server.method("x/work", work)
        client = self.client(server)
        errors = []

        def ask():
            try:
                client.request("x/work")
            except RpcError as exc:
                errors.append(exc.message)

        thread = threading.Thread(target=ask)
        thread.start()
        started.wait(5)
        server.stop(grace=0.05)
        thread.join(5)
        self.assertEqual(reasons, ["the server is shutting down"])
        self.assertIn("shutting down", errors[0])

    def test_what_was_not_begun_can_be_sent_again(self):
        """That is how ``hallway connect`` knows what the next server may do."""
        server = self.server()
        started, release = threading.Event(), threading.Event()
        server.method("x/work", lambda ctx, params: (started.set(), release.wait(5), {})[-1])
        client = self.client(server)
        first = in_thread(client.request, "x/work")
        started.wait(5)
        stopping = in_thread(server.stop)
        wait_until(lambda: server.state == lifecycle.DRAINING)
        with self.assertRaises(RpcError) as caught:
            client.request("x/work")
        self.assertEqual(caught.exception.message, jsonrpc.NOT_BEGUN)
        release.set()
        stopping()
        self.assertEqual(first()["resultType"], "complete")

    def test_a_transport_that_need_not_work(self):
        class Transport:
            name = "fragile"
            is_broken = True
            stops = 0

            def start(self, server):
                if self.is_broken:
                    raise TransportError("the port is taken")

            def stop_accepting(self):
                pass

            def stop(self):
                self.stops += 1

            def endpoint(self):
                return {"type": "fragile"}

        server, fragile = self.server(start=False), Transport()
        server.add_transport(fragile, required=False)
        server.start()
        self.assertEqual(server.transport_problems, {fragile: "the port is taken"})
        self.assertEqual(server.open_transports, [])
        self.assertLogged("the port is taken. The server works without it", "warning")
        self.client(server).ping()
        server.stop()
        self.assertEqual(fragile.stops, 0)
        fragile.is_broken = False
        server.start()
        self.assertEqual(server.transport_problems, {})
        self.assertEqual(server.open_transports, [fragile])
        server.stop()
        self.assertEqual(fragile.stops, 1)
        fragile.is_broken = True
        other = self.server(start=False)
        other.add_transport(fragile)
        with self.assertRaisesRegex(TransportError, "the port is taken"):
            other.start()

    def test_stop_from_inside_a_request(self):
        server = self.server()

        def quit_server(ctx, params):
            server.request_stop("asked to")
            return {}

        server.method("x/quit", quit_server)
        self.client(server).request("x/quit")
        self.assertTrue(server.wait(5))

    def test_mounting_while_running_is_refused(self):
        server = self.server()
        with self.assertRaises(LifecycleError):
            server.mount(Feature())

    def test_configuration_mistakes(self):
        with self.assertRaises(ConfigError):
            Limits(max_queue=-1)
        server = Server()
        with self.assertRaises(ConfigError):
            server.method("ping", lambda ctx, params: {})
        with self.assertRaises(ConfigError):
            server.method("x", lambda ctx, params: {}, lane="slow")

    def test_observers(self):
        server, seen = self.server(), []
        remove = server.observe(lambda event, data: seen.append((event, data.get("method"))))
        self.client(server)
        wait_until(lambda: ("request", "server/discover") in seen)
        remove()
        count = len(seen)
        self.client(server)
        self.assertEqual(len(seen), count)

    def test_status(self):
        status = self.server().status()
        self.assertEqual(status["state"], "running")
        json.dumps(status)


class Wire(ServerCase):
    """Sends raw messages and looks at the raw answers."""

    def connection(self, server=None):
        self.srv = server or self.server()
        self.outbox = Outbox()
        self.conn = Connection(self.srv, name="wire", standalone=StreamSink(self.outbox))
        self.addCleanup(self.conn.close)
        return self.conn

    def ask(self, message, count=1):
        data = message if isinstance(message, bytes) else json.dumps(message).encode()
        self.conn.receive(data, self.conn.standalone)
        return self.read(count)

    def read(self, count=1):
        received = []
        deadline = time.monotonic() + 5
        while len(received) < count and time.monotonic() < deadline:
            received += [json.loads(payload) for payload in self.outbox.take(0.05) or []]
        self.assertEqual(len(received), count, received)
        return received[0] if count == 1 else received

    def assertSilent(self, seconds=0.05):
        time.sleep(seconds)
        self.assertEqual(self.outbox.take(), [])

    def assertError(self, reply, code, request_id=None):
        self.assertEqual(reply["error"]["code"], code, reply)
        self.assertEqual(reply.get("id"), request_id)


class ModernDispatch(Wire):
    def test_discover(self):
        self.connection(self.server(title="T", description="D", instructions="Be kind"))
        result = self.ask(modern(1, "server/discover"))["result"]
        self.assertEqual(result["resultType"], "complete")
        self.assertIn("2026-07-28", result["supportedVersions"])
        self.assertEqual(result["instructions"], "Be kind")
        self.assertGreaterEqual(result["ttlMs"], 0)
        self.assertIn(result["cacheScope"], ("public", "private"))
        self.assertEqual(
            result["_meta"][versions.META_SERVER_INFO],
            {"name": "test-server", "version": "9.9", "title": "T", "description": "D"},
        )

    def test_metadata_is_required(self):
        self.connection()
        self.assertError(self.ask(legacy(1, "server/discover")), jsonrpc.INVALID_PARAMS, 1)
        self.assertError(self.ask(legacy(2, "tools/list")), jsonrpc.INVALID_PARAMS, 2)

    def test_unsupported_version(self):
        self.connection()
        reply = self.ask(modern("a", "server/discover", protocolVersion="1900-01-01"))
        self.assertError(reply, jsonrpc.UNSUPPORTED_PROTOCOL_VERSION, "a")
        self.assertEqual(reply["error"]["data"]["requested"], "1900-01-01")

    def test_legacy_methods_do_not_exist(self):
        self.connection()
        for method in ("initialize", "ping", "logging/setLevel", "nonsense"):
            self.assertError(self.ask(modern(1, method)), jsonrpc.METHOD_NOT_FOUND, 1)

    def test_malformed_messages(self):
        self.connection()
        self.assertError(self.ask(b"{"), jsonrpc.PARSE_ERROR)
        self.assertError(self.ask(b"5"), jsonrpc.INVALID_REQUEST)
        self.assertError(self.ask({"id": 5, "method": "ping"}), jsonrpc.INVALID_REQUEST, 5)
        self.assertError(self.ask([modern(1, "server/discover")]), jsonrpc.INVALID_REQUEST)
        bad = {"jsonrpc": "2.0", "id": 7, "method": "server/discover", "params": [1]}
        self.assertError(self.ask(bad), jsonrpc.INVALID_PARAMS, 7)

    def test_notifications_are_never_answered(self):
        self.connection()
        for message in (
            {"jsonrpc": "2.0", "method": "notifications/unknown"},
            {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 99}},
            {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": {}}},
            {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": [1]},
            {"jsonrpc": "2.0", "method": "tools/call"},
            {"jsonrpc": "2.0", "id": 1, "result": {}},
        ):
            self.conn.receive(json.dumps(message).encode(), self.conn.standalone)
        self.assertSilent()

    def test_handler_errors(self):
        server = self.server()

        def crash(ctx, params):
            raise ValueError("secret detail")

        def leave(ctx, params):
            raise SystemExit(3)

        def refuse(ctx, params):
            raise RpcError(12345, "no", {"why": object()})

        server.method("x/crash", crash)
        server.method("x/exit", leave)
        server.method("x/refuse", refuse)
        server.method("x/bad", lambda ctx, params: {"value": {1, 2}})
        server.method("x/nan", lambda ctx, params: {"value": float("nan")})
        self.connection(server)
        for method in ("x/crash", "x/exit", "x/bad", "x/nan"):
            reply = self.ask(modern(1, method))
            self.assertError(reply, jsonrpc.INTERNAL_ERROR, 1)
            self.assertNotIn("secret", json.dumps(reply))
        self.assertError(self.ask(modern(1, "x/refuse")), 12345, 1)
        self.assertLogged("secret detail", "error")

    def test_an_id_can_be_reused_but_not_shared(self):
        server = self.server()
        release = threading.Event()
        server.method("x/wait", lambda ctx, params: release.wait(5) and {})
        self.connection(server)
        self.conn.receive(json.dumps(modern(1, "x/wait")).encode(), self.conn.standalone)
        self.assertError(self.ask(modern(1, "server/discover")), jsonrpc.INVALID_REQUEST, 1)
        self.assertIn("result", self.ask(modern("1", "server/discover")))
        release.set()
        self.assertIn("result", self.read())
        self.assertIn("result", self.ask(modern(1, "server/discover")))

    def test_too_many_requests(self):
        server = self.server(limits=Limits(max_in_flight=3))
        release = threading.Event()
        server.method("x/wait", lambda ctx, params: release.wait(5) and {}, lane=HEAVY)
        self.connection(server)
        for number in range(3):
            self.conn.receive(json.dumps(modern(number, "x/wait")).encode(), self.conn.standalone)
        reply = self.ask(modern(3, "x/wait"))
        self.assertError(reply, jsonrpc.INTERNAL_ERROR, 3)
        self.assertEqual(reply["error"]["data"]["reason"], "busy")
        release.set()
        self.read(3)

    def test_client_facts(self):
        server, seen = self.server(), {}

        def look(ctx, params):
            seen.update(
                form=ctx.client_supports("elicitation", "form"),
                url=ctx.client_supports("elicitation", "url"),
                roots=ctx.client_supports("roots"),
                info=ctx.client_info,
                modern=ctx.modern,
            )
            return {}

        server.method("x/look", look, lane=INLINE)
        self.connection(server)
        self.ask(modern(1, "x/look", clientCapabilities={"elicitation": {}}))
        self.assertEqual((seen["form"], seen["url"], seen["roots"]), (True, False, False))
        self.ask(modern(1, "x/look", clientCapabilities={"elicitation": {"url": {}}, "roots": {}}))
        self.assertEqual((seen["form"], seen["url"], seen["roots"]), (False, True, True))
        self.assertEqual(seen["info"]["name"], "tests")


class ProgressAndLogs(Wire):
    def serve(self, handler):
        server = self.server(limits=Limits(progress_interval=0))
        server.method("x/run", handler)
        return self.connection(server)

    def test_progress_only_increases_and_stops_at_the_end(self):
        contexts = []

        def run(ctx, params):
            contexts.append(ctx)
            for value in (1, 1, 0.5, 2, float("nan"), 3):
                ctx.progress(value, 3)
            return {}

        self.serve(run)
        request = modern(1, "x/run")
        request["params"]["_meta"]["progressToken"] = "tok"
        *updates, final = self.ask(request, 4)
        self.assertEqual([u["params"]["progress"] for u in updates], [1, 2, 3])
        self.assertEqual({u["params"]["progressToken"] for u in updates}, {"tok"})
        self.assertIn("result", final)
        self.assertFalse(contexts[0].progress(4))
        self.assertSilent()

    def test_progress_needs_a_token(self):
        self.serve(lambda ctx, params: {"sent": ctx.progress(1)})
        self.assertFalse(self.ask(modern(1, "x/run"))["result"]["sent"])

    def test_progress_is_rate_limited(self):
        server = self.server(limits=Limits(progress_interval=30))

        def run(ctx, params):
            return {"sent": [ctx.progress(i, 100) for i in range(1, 101)]}

        server.method("x/run", run)
        self.connection(server)
        request = modern(1, "x/run")
        request["params"]["_meta"]["progressToken"] = 0
        *_, final = self.ask(request, 7)
        sent = final["result"]["sent"]
        # A few may follow each other closely, and the last one is never lost.
        self.assertEqual(
            [number for number, was in enumerate(sent, 1) if was], [1, 2, 3, 4, 5, 100]
        )

    def test_logs_only_on_request(self):
        def run(ctx, params):
            return {"sent": [ctx.log(level, level) for level in ("debug", "warning", "error")]}

        self.serve(run)
        self.assertEqual(self.ask(modern(1, "x/run"))["result"]["sent"], [False] * 3)
        first, second, final = self.ask(modern(1, "x/run", logLevel="warning"), 3)
        self.assertEqual(first["method"], "notifications/message")
        self.assertEqual(
            [first["params"]["level"], second["params"]["level"]], ["warning", "error"]
        )
        self.assertEqual(final["result"]["sent"], [False, True, True])


class Cancelling(Wire):
    def test_client_cancels(self):
        server = self.server()
        started, stopped = threading.Event(), threading.Event()

        def run(ctx, params):
            started.set()
            ctx.cancel.wait(10)
            stopped.set()
            return {"late": True}

        server.method("x/run", run)
        self.connection(server)
        self.conn.receive(json.dumps(modern(1, "x/run")).encode(), self.conn.standalone)
        started.wait(5)
        cancelled = {"requestId": 1, "reason": "changed my mind"}
        notice = {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": cancelled}
        self.conn.receive(json.dumps(notice).encode(), self.conn.standalone)
        self.assertTrue(stopped.wait(5))
        self.assertSilent()
        self.assertLogged("changed my mind")
        self.assertIn("result", self.ask(modern(1, "server/discover")))  # the id is free again

    def test_cancelled_before_it_started(self):
        server = self.server(limits=Limits(heavy_threads=1))
        release, ran = threading.Event(), []
        server.method("x/wait", lambda ctx, params: release.wait(5) and {}, lane=HEAVY)
        server.method("x/run", lambda ctx, params: ran.append(1) or {}, lane=HEAVY)
        self.connection(server)
        for message in (
            modern(1, "x/wait"),
            modern(2, "x/run"),
            {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 2}},
        ):
            self.conn.receive(json.dumps(message).encode(), self.conn.standalone)
        release.set()
        self.assertEqual(self.read()["id"], 1)
        self.assertSilent()
        self.assertEqual(ran, [])
        wait_until(lambda: not server._running)

    def test_disconnecting_cancels_everything(self):
        server, reasons = self.server(), []
        started = threading.Event()

        def run(ctx, params):
            ctx.cancel.on_cancel(lambda: reasons.append(ctx.cancel.reason))
            started.set()
            ctx.cancel.wait(10)
            return {}

        server.method("x/run", run)
        self.connection(server)
        self.conn.receive(json.dumps(modern(1, "x/run")).encode(), self.conn.standalone)
        started.wait(5)
        self.conn.close()
        self.assertEqual(reasons, ["the client disconnected"])


class LegacyDispatch(Wire):
    def handshake(self, version="2024-11-05", server=None, capabilities=None):
        self.connection(server)
        reply = self.ask(initialize(version=version, capabilities=capabilities))
        self.conn.receive(json.dumps(INITIALIZED).encode(), self.conn.standalone)
        return reply["result"]

    def test_every_legacy_version(self):
        for version in versions.LEGACY_VERSIONS:
            with self.subTest(version=version):
                result = self.handshake(version, self.server(title="T", description="D"))
                self.assertEqual(result["protocolVersion"], version)
                self.assertNotIn("resultType", result)
                self.assertNotIn("_meta", result)
                self.assertEqual("title" in result["serverInfo"], version >= "2025-06-18")
                self.assertEqual("description" in result["serverInfo"], version >= "2025-11-25")
                self.assertEqual(self.ask(legacy(2, "ping"))["result"], {})

    def test_unknown_version_gets_the_latest(self):
        self.assertEqual(self.handshake("2023-01-01")["protocolVersion"], "2025-11-25")

    def test_ping_before_the_handshake(self):
        self.connection()
        self.assertEqual(self.ask(legacy(1, "ping"))["result"], {})

    def test_modern_fields_are_left_out(self):
        server = self.server()
        server.method(
            "x/list", lambda ctx, params: {"items": [], "ttlMs": 5, "cacheScope": "public"}
        )
        self.handshake(server=server)
        self.assertEqual(self.ask(legacy(2, "x/list"))["result"], {"items": []})

    def test_both_eras_on_one_connection(self):
        self.handshake()
        self.assertIn("supportedVersions", self.ask(modern(5, "server/discover"))["result"])
        self.assertEqual(self.ask(legacy(6, "ping"))["result"], {})

    def test_bad_initialize(self):
        self.connection()
        self.assertError(self.ask(legacy(1, "initialize", {})), jsonrpc.INVALID_PARAMS, 1)
        self.assertError(self.ask(legacy(1, "tools/list")), jsonrpc.INVALID_PARAMS, 1)

    def test_log_level(self):
        server = self.server()
        server.method("x/run", lambda ctx, params: {"sent": ctx.log("info", "x")})
        self.handshake(server=server)
        self.ask(legacy(2, "x/run"), 2)
        self.ask(legacy(3, "logging/setLevel", {"level": "error"}))
        self.assertFalse(self.ask(legacy(4, "x/run"))["result"]["sent"])
        reply = self.ask(legacy(5, "logging/setLevel", {"level": "loud"}))
        self.assertError(reply, jsonrpc.INVALID_PARAMS, 5)

    def test_batches(self):
        self.handshake("2025-03-26")
        cancelled = {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {}}
        batch = [legacy(1, "ping"), cancelled, legacy(2, "nope"), 5, initialize(3)]
        replies = self.ask(batch)
        self.assertEqual({reply.get("id") for reply in replies}, {1, 2, 3, None})
        self.assertError(self.ask([]), jsonrpc.INVALID_REQUEST)
        self.conn.receive(json.dumps([cancelled]).encode(), self.conn.standalone)
        self.assertSilent()

    def test_no_batches_in_other_versions(self):
        self.handshake("2025-06-18")
        self.assertError(self.ask([legacy(1, "ping")]), jsonrpc.INVALID_REQUEST)

    def test_list_changes_are_broadcast_after_the_handshake(self):
        server = self.server()
        server.hub.offer("tools")
        self.connection(server)
        self.ask(initialize())
        server.hub.list_changed("tools")
        self.assertSilent()
        self.conn.receive(json.dumps(INITIALIZED).encode(), self.conn.standalone)
        server.hub.list_changed("tools")
        server.hub.list_changed("prompts")  # not offered
        self.assertEqual(
            self.read(), {"jsonrpc": "2.0", "method": "notifications/tools/list_changed"}
        )


class Subscriptions(ServerCase):
    def test_only_what_was_asked_for(self):
        server = self.server()
        server.hub.offer("tools", "prompts", "resources", "resource_updates")
        client = self.client(server)
        with client.listen(tools=True, uris=["file:///d", "file:///e.txt"]) as events:
            self.assertEqual(
                events.honored,
                {"toolsListChanged": True, "resourceSubscriptions": ["file:///d", "file:///e.txt"]},
            )
            server.hub.list_changed("prompts")
            server.hub.resource_updated("file:///other")
            server.hub.resource_updated("file:///dd")
            server.hub.resource_updated("file:///d/inner.txt")
            server.hub.list_changed("tools")
            method, params = events.get(5)
            self.assertEqual(method, "notifications/resources/updated")
            self.assertEqual(params["uri"], "file:///d/inner.txt")
            self.assertEqual(params["_meta"][versions.META_SUBSCRIPTION_ID], events.id)
            self.assertEqual(events.get(5)[0], "notifications/tools/list_changed")
        wait_until(lambda: not server.hub.watched_uris())

    def test_unsupported_kinds_are_not_acknowledged(self):
        server = self.server()
        server.hub.offer("tools")
        client = self.client(server)
        with client.listen(tools=True, prompts=True, uris=["file:///x"]) as events:
            self.assertEqual(events.honored, {"toolsListChanged": True})

    def test_invalid_filters(self):
        server = self.server()
        client = self.client(server)
        for bad in (
            None,
            [],
            {"toolsListChanged": 1},
            {"resourceSubscriptions": "x"},
            {"resourceSubscriptions": [1]},
        ):
            with self.subTest(bad=bad), self.assertRaises(RpcError) as caught:
                client.request("subscriptions/listen", {"notifications": bad})
            self.assertEqual(caught.exception.code, jsonrpc.INVALID_PARAMS)

    def test_server_stop_ends_subscriptions_properly(self):
        server = self.server()
        server.hub.offer("tools")
        events = self.client(server).listen(tools=True)
        server.stop()
        self.assertEqual(list(events), [])
        self.assertIsNone(events.error)

    def test_interest_callbacks(self):
        server, seen = self.server(), []
        server.hub.offer("tools")
        server.hub.on_interest(lambda: seen.append(server.hub.wanted("tools")))
        client = self.client(server)
        client.listen(tools=True).close()
        wait_until(lambda: seen == [True, False])

    def test_many_events_are_merged(self):
        server = self.server()
        server.hub.offer("tools")
        client = self.client(server)
        with client.listen(tools=True) as events:
            for _ in range(1000):
                server.hub.list_changed("tools")
            received = 0
            while events.get(0.1):
                received += 1
            self.assertTrue(1 <= received < 1000, received)


QUESTION = {
    "method": "elicitation/create",
    "params": {
        "mode": "form",
        "message": "Your name?",
        "requestedSchema": {"type": "object", "properties": {"name": {"type": "string"}}},
    },
}


class AskingTheClient(Wire):
    def ask_twice(self, ctx, params):
        first = ctx.ask_client({"name": QUESTION})["name"]
        second = ctx.ask_client({"roots": {"method": "roots/list"}})["roots"]
        return {"content": [], "first": first, "second": second, "state": None}

    def serve(self, handler=None):
        server = self.server()
        server.method("tools/call", handler or self.ask_twice, lane=HEAVY)
        self.connection(server)
        return server

    def call(self, request_id=1, name="t", capabilities=None, **params):
        capabilities = {"elicitation": {}, "roots": {}} if capabilities is None else capabilities
        body = {"name": name, "arguments": {}, **params}
        return self.ask(modern(request_id, "tools/call", body, clientCapabilities=capabilities))

    def test_two_rounds(self):
        self.serve()
        first = self.call()["result"]
        self.assertEqual(first["resultType"], "input_required")
        self.assertEqual(first["inputRequests"], {"name": QUESTION})
        answer = {"action": "accept", "content": {"name": "Ada"}}
        second = self.call(
            2, inputResponses={"name": answer, "junk": {}}, requestState=first["requestState"]
        )["result"]
        self.assertEqual(second["inputRequests"], {"roots": {"method": "roots/list"}})
        done = self.call(
            3, inputResponses={"roots": {"roots": []}}, requestState=second["requestState"]
        )["result"]
        self.assertEqual(done["first"], answer)
        self.assertEqual(done["second"], {"roots": []})

    def test_missing_answers_are_asked_for_again(self):
        self.serve()
        first = self.call()["result"]
        again = self.call(2, inputResponses={}, requestState=first["requestState"])["result"]
        self.assertEqual(again["inputRequests"], {"name": QUESTION})

    def test_state_is_protected(self):
        server = self.serve()
        state = self.call()["result"]["requestState"]
        head, body, mac = state.split(".")
        forged = [
            "",
            "x",
            f"{head}.{body}.{'0' * len(mac)}",
            f"{head}.{body[:-2]}AA.{mac}",
            f"h2.{body}.{mac}",
            state + "é",
            5,
            "x" * 300_000,
        ]
        for token in forged:
            with self.subTest(token=str(token)[:40]):
                self.assertError(self.call(2, requestState=token), jsonrpc.INVALID_PARAMS, 2)
        with self.subTest("another request"):
            reply = self.call(2, name="other", requestState=state)
            self.assertError(reply, jsonrpc.INVALID_PARAMS, 2)
        with self.subTest("another client"):
            self.conn.principal = "someone else"
            self.assertError(self.call(2, requestState=state), jsonrpc.INVALID_PARAMS, 2)
            self.conn.principal = "local"
        with self.subTest("expired"):
            server.limits.input_ttl = -10
            old = self.call()["result"]["requestState"]
            self.assertError(self.call(2, requestState=old), jsonrpc.INVALID_PARAMS, 2)

    def test_malformed_answers(self):
        self.serve()
        for bad in ([], "x", {"name": 5}):
            reply = self.call(1, inputResponses=bad)
            self.assertError(reply, jsonrpc.INVALID_PARAMS, 1)

    def test_only_what_the_client_supports(self):
        self.serve()
        reply = self.call(capabilities={"roots": {}})
        self.assertError(reply, jsonrpc.MISSING_CLIENT_CAPABILITY, 1)
        self.assertEqual(reply["error"]["data"], {"requiredCapabilities": {"elicitation": {}}})

    def test_only_three_methods_may_ask(self):
        server = self.server()

        def nosy(ctx, params):
            raise InputRequired({"q": QUESTION})

        server.method("tools/list", nosy)
        self.connection(server)
        request = modern(1, "tools/list", clientCapabilities={"elicitation": {}})
        self.assertError(self.ask(request), jsonrpc.INTERNAL_ERROR, 1)

    def test_handler_state(self):
        from hallway.server import interact

        def count(ctx, params):
            step = (interact.user_state(ctx) or 0) + 1
            if step < 3:
                raise InputRequired({}, state=step)
            return {"content": [], "steps": step}

        self.serve(count)
        result = self.call()["result"]
        for request_id in (2, 3):
            self.assertNotIn("inputRequests", result)
            result = self.call(request_id, requestState=result["requestState"])["result"]
        self.assertEqual(result["steps"], 3)

    def test_legacy_clients_are_asked_directly(self):
        server = self.serve()
        client = self.client(
            server,
            protocol="2025-06-18",
            on_elicit=lambda params: {"action": "accept", "content": {"echo": params["message"]}},
            roots=[{"uri": "file:///r"}],
        )
        result = client.call_tool("t")
        self.assertEqual(result["first"]["content"], {"echo": "Your name?"})
        self.assertEqual(result["second"], {"roots": [{"uri": "file:///r"}]})

    def test_questions_have_numbers_of_their_own(self):
        """A bridge can pass on those of several servers."""
        numbers = []
        for _ in range(2):
            self.connection(self.serve())
            self.ask(initialize(version="2025-06-18", capabilities={"elicitation": {}}))
            self.conn.receive(json.dumps(INITIALIZED).encode(), self.conn.standalone)
            numbers.append(self.ask(legacy(2, "tools/call", {"name": "t"}))["id"])
        self.assertNotEqual(*numbers)

    def test_legacy_client_without_support(self):
        client = self.client(self.serve(), protocol="2024-11-05")
        with self.assertRaisesRegex(RpcError, "does not support elicitation"):
            client.call_tool("t")

    def test_legacy_client_that_refuses_or_never_answers(self):
        server = self.serve()
        server.limits.client_reply_seconds = 0.1

        def refuse(params):
            raise RpcError(-1, "not now")

        client = self.client(server, protocol="legacy", on_elicit=refuse, roots=[])
        with self.assertRaisesRegex(RpcError, "not now"):
            client.call_tool("t")
        slow = self.client(server, protocol="legacy", on_elicit=lambda p: time.sleep(1), roots=[])
        with self.assertRaisesRegex(RpcError, "did not answer"):
            slow.call_tool("t")

    def test_cancelling_while_the_client_is_asked(self):
        server = self.serve()
        asked, token = threading.Event(), CancelToken()

        def think(params):
            asked.set()
            time.sleep(0.5)
            return {"action": "cancel"}

        client = self.client(server, protocol="legacy", on_elicit=think, roots=[])
        threading.Thread(target=lambda: (asked.wait(5), token.cancel()), daemon=True).start()
        with self.assertRaises(RequestCancelled):
            client.call_tool("t", cancel=token)
        wait_until(lambda: not server._running)


class Negotiation(ServerCase):
    def test_client_prefers_modern(self):
        client = self.client(self.server())
        self.assertEqual((client.era, client.server_info["name"]), ("modern", "test-server"))

    def test_exact_versions(self):
        server = self.server()
        for version in versions.SUPPORTED_VERSIONS:
            with self.subTest(version=version):
                self.assertEqual(self.client(server, protocol=version).protocol_version, version)

    def test_unknown_version(self):
        with self.assertRaises(ClientError):
            Client.in_process(self.server(), protocol="1999-01-01").connect()

    def test_timeout(self):
        server = self.server()
        cancelled = threading.Event()
        server.method("x/slow", lambda ctx, params: (ctx.cancel.wait(10) and cancelled.set()) or {})
        client = self.client(server)
        with self.assertRaisesRegex(ClientError, "not answered within"):
            client.request("x/slow", timeout=0.05)
        self.assertTrue(cancelled.wait(5))  # the server was told

    def test_cancelled_at_the_wrong_moment(self):
        """Before the request has been sent, or while it is."""
        server = self.server()
        begun, cancelled = [], threading.Event()

        def slow(ctx, params):
            begun.append(params)
            if ctx.cancel.wait(10):
                cancelled.set()
            return {}

        server.method("x/slow", slow)
        client = self.client(server)
        token = CancelToken()
        token.cancel()
        with self.assertRaises(RequestCancelled):
            client.request("x/slow", cancel=token)
        self.assertEqual(begun, [])

        token, send = CancelToken(), client._link.send

        def cancel_first(payload, message):
            token.cancel()
            send(payload, message)

        client._link.send = cancel_first
        with self.assertRaises(RequestCancelled):
            client.request("x/slow", cancel=token)
        # The server may not have begun yet. Otherwise it knows that it can stop.
        self.assertTrue(cancelled.wait(1) or not begun)

    def test_the_server_ends(self):
        """A client in the same process learns it, too."""
        server, lost = self.server(), []
        client = Client.in_process(server, on_lost=lost.append).connect()
        self.addCleanup(client.close)
        self.assertTrue(client.is_open)
        server.stop()
        wait_until(lambda: not client.is_open)
        self.assertEqual(lost, ["the connection was closed"])
        with self.assertRaisesRegex(ClientError, "the connection was closed"):
            client.list_tools()


if __name__ == "__main__":
    unittest.main()
