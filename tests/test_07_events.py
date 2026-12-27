"""Stage 7: telling plugins, scripts and apps what has happened."""

import json
import os
import re
import signal
import sqlite3
import subprocess
import sys
import textwrap
import threading
import time
import unittest
from unittest import mock

from hallway import Context, Event, EventLog, Hallway, Registry, background, on, tool
from hallway.background.lock import Lock
from hallway.errors import RpcError, ToolError
from hallway.events import bus as buses
from hallway.events.event import check_name, check_pattern, matches, to_text
from hallway.events.handler import Handler
from hallway.kit.item import items_of
from hallway.protocol import jsonrpc
from hallway.server import inner
from hallway.server.connection import Connection
from hallway.testing import FakeContext, handle, run

from .support import ROOT, ServerCase, in_thread, python_command, wait_until
from .test_03_cli import CommandCase
from .test_07_api import ApiCase


class Names(unittest.TestCase):
    def test_names(self):
        for name in ("on", "lamp.on", "a-b.c_d.9", "x" * 100):
            self.assertEqual(check_name(name), name)
        for name in ("", ".on", "lamp.", "lamp..on", "lamp on", "lampe.ä", "lamp.*", "x" * 101, 5):
            with self.subTest(name), self.assertRaises(ToolError):
                check_name(name)

    def test_patterns(self):
        for pattern in ("*", "lamp.*", "*.on", "la*n", "lamp.on"):
            self.assertEqual(check_pattern(pattern), pattern)
        for pattern in ("", "lamp.?", "[a]", "lamp on", ".*", None):
            with self.subTest(pattern), self.assertRaises(ToolError):
                check_pattern(pattern)

    def test_the_file_and_the_bus_agree_on_patterns(self):
        log = EventLog()
        names = ["on", "lamp.on", "lamp.off", "lamp.kitchen.on", "lamps.on", "Lamp.on", "a-b.c_d"]
        for name in names:
            log.emit(name)
        for pattern in ("*", "on", "lamp.*", "*.on", "l*n", "lamp*", "a-b.*", "lamp.*.on", "x.*"):
            with self.subTest(pattern):
                found = [event.name for event in log.recent(pattern)]
                self.assertEqual(found, [name for name in names if matches((pattern,), name)])
        self.assertEqual([e.name for e in log.recent("on", "lamp.o*")], names[:3])

    def test_data(self):
        self.assertEqual(to_text({"ä": [1, None]}), '{"ä":[1,null]}')
        for data in ([1], "text", {"a": object()}, {"a": float("nan")}, {"a": "x" * 70_000}):
            with self.subTest(str(data)[:20]), self.assertRaises(ToolError):
                to_text(data)

    def test_what_others_are_told(self):
        event = Event(7, 1_700_000_000.25, "lamp.on", {"room": "hall"}, "lamps", 2)
        self.assertEqual(Event(*json.loads(json.dumps(event.pack()))).pack(), event.pack())
        found = event.to_dict()
        self.assertRegex(found.pop("time"), r"^2023-11-1\dT\d\d:\d\d:20\.250[+-]\d\d:\d\d$")
        self.assertEqual(
            found, {"id": 7, "name": "lamp.on", "data": {"room": "hall"}, "source": "lamps"}
        )
        self.assertNotIn("source", Event(1, 0.0, "a", {}).to_dict())


class Log(ServerCase):
    def setUp(self):
        super().setUp()
        self.folder = os.path.join(self.tempdir(), "events")

    def open(self, **options):
        found = EventLog(self.folder, **options)
        self.addCleanup(found.close)
        return found

    def test_sending_and_finding(self):
        first, second = self.open(), self.open()
        before = time.time()
        sent = first.emit("lamp.on", {"room": "hall"}, source="me")
        first.emit("door.open")
        self.assertEqual(second.last_id(), 2)
        self.assertEqual([event.name for event in second.after(0)], ["lamp.on", "door.open"])
        self.assertEqual([event.name for event in second.after(0, ["door.*"])], ["door.open"])
        self.assertEqual([event.name for event in second.after(sent.id)], ["door.open"])
        self.assertEqual(second.after(0, limit=1)[0].pack(), sent.pack())
        self.assertEqual(second.after(0, since=time.time() + 5), [])
        self.assertEqual(second.last_before(before), 0)
        self.assertEqual(second.last_before(time.time() + 1), 2)
        self.assertEqual([event.name for event in second.recent(limit=1)], ["door.open"])
        for wrong in (("a b", {}), ("a", [1])):
            with self.assertRaises(ToolError):
                first.emit(*wrong)

    def test_only_the_owner_can_read_it(self):
        self.open().emit("a")
        self.assertEqual(os.stat(self.folder).st_mode & 0o777, 0o700)
        self.assertEqual(os.stat(os.path.join(self.folder, "events.db")).st_mode & 0o777, 0o600)

    def test_old_events_are_forgotten(self):
        log = self.open(keep=20)
        for number in range(105):
            log.emit("tick", {"number": number})
        numbers = [event.data["number"] for event in log.after(0, limit=1000)]
        self.assertEqual((numbers[0], numbers[-1]), (80, 104))
        log.close()
        self.assertEqual(self.open().last_id(), 105)

    def test_waiting(self):
        """Also for what other processes send, and without asking again and again."""
        log = self.open()
        log.emit("lamp.on")
        with subprocess.Popen(
            python_command(
                f"""
from hallway import EventLog
for event in EventLog({self.folder!r}).follow("lamp.*", seconds=10):
    print(event.name, event.data, flush=True)
    if event.name == "lamp.end":
        break
                """
            ),
            stdout=subprocess.PIPE,
            text=True,
        ) as process:
            time.sleep(0.4)
            log.emit("lamp.off", {"room": "hall"})
            self.assertEqual(process.stdout.readline(), "lamp.off {'room': 'hall'}\n")
            log.emit("door.open")
            log.emit("lamp.end")
            self.assertEqual(process.stdout.readline(), "lamp.end {}\n")
            self.assertEqual(process.wait(5), 0)

    def test_waiting_for_a_while(self):
        log = self.open()
        self.assertEqual(list(log.follow(seconds=0.05)), [])
        log.emit("a")
        self.assertEqual([event.name for event in log.follow(last=0, seconds=0.05)], ["a"])
        memory = EventLog()
        found = memory.follow(seconds=2)
        memory.emit("b")
        self.assertEqual(next(found).name, "b")
        found.close()
        with self.assertRaises(ToolError):
            log.follow("a b")

    def test_a_number_from_another_file(self):
        """The file was damaged, and a new one has begun to count again."""
        log = self.open()
        for _ in range(3):
            log.emit("a")
        follower = log.follow(last=2, seconds=2)
        self.assertEqual(next(follower).id, 3)
        log.close()
        with open(os.path.join(self.folder, "events.db"), "wb") as file:
            file.write(b"nonsense" * 1000)
        for ending in ("-wal", "-shm"):
            if os.path.exists(os.path.join(self.folder, "events.db" + ending)):
                os.unlink(os.path.join(self.folder, "events.db" + ending))
        self.open().emit("b")
        self.assertLogged("is damaged")
        self.assertEqual(next(follower).name, "b")
        follower.close()

    def test_what_handlers_have_seen(self):
        first, second = self.open(), self.open()
        self.assertEqual(first.add_handler("x", 5), 5)
        self.assertEqual(second.add_handler("x", 9), 5)
        self.assertTrue(first.claim("x", 5, 6))
        self.assertFalse(second.claim("x", 5, 6))
        self.assertTrue(second.claim("x", 6, 8))
        second.note_failure("x", "no luck")
        found = first.handlers()["x"]
        self.assertLess(abs(found.pop("failed_at") - time.time()), 5)
        self.assertEqual(found, {"seen": 8, "runs": 2, "error": "no luck"})
        self.assertEqual(first.add_handler("x", 9, 7), 8)
        self.assertEqual(first.add_handler("x", 0, 9), 9)
        self.assertEqual(first.add_handler("y", 3, 4), 4)


class Definitions(unittest.TestCase):
    def test_what_a_function_says(self):
        @on("lamp.on", "door.*")
        def light(room: str, level: int = 5, *, ctx, event: Event):
            """Switches it on.

            More about it.
            """

        [handler] = items_of(light)
        definition = handler.definition()
        self.assertEqual(definition["events"], ["lamp.on", "door.*"])
        self.assertTrue(definition["description"].startswith("Switches it on."))
        self.assertEqual(list(definition["inputSchema"]["properties"]), ["room", "level"])
        self.assertEqual(definition["inputSchema"]["required"], ["room"])
        self.assertTrue(definition["name"].endswith(".light"))
        self.assertEqual(handler.extra(), {"max_age": 3600.0})

    def test_several_times(self):
        @on("b", timeout=5, max_age=None)
        @on("a", "b")
        def function():
            pass

        [handler] = items_of(function)
        self.assertEqual(handler.events, ("b", "a"))
        self.assertEqual(handler.extra(), {"max_age": None, "timeout": 5})

    def test_mistakes(self):
        with self.assertRaises(TypeError):
            on()(lambda: None)
        with self.assertRaises(ToolError):
            on("a b")(lambda: None)
        self.assertIn("lamp", repr(Handler(lambda: None, ("lamp",), name="x")))

    def test_trying_one(self):
        """What ``hallway.testing`` offers for the tests of a plugin."""
        found = []

        @on("lamp.*")
        def light(ctx: Context, room: str, level: int = 5):
            found.append((room, level))
            ctx.emit("light.on", room=room)

        ctx = FakeContext()
        handle(light, "lamp.on", ctx=ctx, room="hall", level="7", more="ignored")
        self.assertEqual(found, [("hall", 7)])
        self.assertEqual(ctx.emitted, [("light.on", {"room": "hall"})])
        for name, data in (("door.open", {"room": "x"}), ("lamp.on", {}), ("a b", {})):
            with self.subTest(name), self.assertRaises(ToolError):
                handle(light, name, **data)
        with self.assertRaises(ToolError):
            handle(print, "lamp.on")

    def test_everything_that_comes_with_an_event(self):
        found = []

        @on("a")
        def all_of_it(event, **data):
            found.append((event.name, data))

        @on("a")
        def only_the_event(event):
            found.append(event.data)

        handle(all_of_it, "a", x=1, y=[2])
        handle(only_the_event, "a", x=1)
        self.assertEqual(found, [("a", {"x": 1, "y": [2]}), {"x": 1}])


class BusCase(ServerCase):
    def setUp(self):
        super().setUp()
        self.base = os.path.realpath(self.tempdir())
        self.plugins = os.path.join(self.base, "plugins")

    def app(self, *things, start=True, home=True, **options):
        options.setdefault("calls_per_minute", 0)
        app = Hallway("test", home=self.base if home else None, **options)
        app.events.add(*things)
        self.addCleanup(app.server.stop, grace=0.1)
        if start:
            app.start()
        return app

    def write(self, name, source):
        path = os.path.join(self.plugins, name)
        os.makedirs(self.plugins, exist_ok=True)
        with open(path, "w", encoding="utf-8") as file:
            file.write("from hallway import *\n" + textwrap.dedent(source))
        return path

    def outside(self):
        """The log as another program sees it."""
        found = EventLog(os.path.join(self.base, "events"))
        self.addCleanup(found.close)
        return found

    def dealt_with(self, app):
        self.assertTrue(app.events.wait(20), "the handlers do not finish")


class Handlers(BusCase):
    def test_what_they_get(self):
        found = []

        @on("lamp.*")
        def light(room: str, event: Event, ctx: Context):
            found.append((room, event.name, event.source, ctx.client))

        app = self.app(light, home=False)
        app.events.emit("lamp.on", room="hall", extra=1)
        app.events.emit("door.open")
        app.events.emit("lamp.off", {"room": "attic"})
        self.dealt_with(app)
        self.assertEqual(
            [entry[:3] for entry in found],
            [("hall", "lamp.on", "test"), ("attic", "lamp.off", "test")],
        )
        self.assertNothingLoggedAbove()

    def test_one_event_after_the_other(self):
        """So a handler need not protect anything against itself."""
        found, active = [], []

        @on("tick")
        def slow(number: int):
            active.append(number)
            time.sleep(0.005)
            found.append((number, len(active)))
            active.remove(number)

        app = self.app(slow, home=False)
        for number in range(20):
            app.events.emit("tick", number=number)
        self.dealt_with(app)
        self.assertEqual(found, [(number, 1) for number in range(20)])

    def test_several_at_once(self):
        """One that takes long does not keep the others from working."""
        release, found = threading.Event(), []

        @on("a")
        def slow():
            release.wait(10)
            found.append("slow")

        @on("a")
        def fast():
            found.append("fast")

        app = self.app(slow, fast, home=False)
        app.tool(name="hello")(lambda: found.append("tool"))
        app.events.emit("a")
        wait_until(lambda: found == ["fast"])
        self.assertFalse(app.events.wait(0.05))
        with app.client() as client:  # and nobody else either
            client.call_tool("hello")
        release.set()
        self.dealt_with(app)
        self.assertEqual(found, ["fast", "tool", "slow"])

    def test_async_functions(self):
        found = []

        @on("a")
        async def later():
            found.append("yes")

        app = self.app(later, home=False)
        app.events.emit("a")
        self.dealt_with(app)
        self.assertEqual(found, ["yes"])

    def test_failures(self):
        found = []

        @on("a")
        def broken(number: int):
            found.append(number)
            if number == 1:
                raise ToolError("The lamp does not answer.")
            if number == 2:
                raise ValueError("oh")
            if number == 3:
                time.sleep(5)

        app = self.app(home=False)
        app.events.add(broken)
        app.on("a", name="asks")(lambda ctx: ctx.ask("Really?"))
        app.on("slow", name="slow", timeout=0.1)(lambda ctx: time.sleep(1))
        for number in ("x", 1, 2, 4):
            app.events.emit("a", number=number)
        self.dealt_with(app)
        self.assertEqual(found, [1, 2, 4])
        for text in (
            "broken failed for a: The data of a for test_07_events.broken are not right:\n- number: ",
            "broken failed for a: The lamp does not answer.",
            "asks failed for a: ",
            "oh",
        ):
            self.assertLogged(text)
        known = app.events.log.handlers()
        [name] = [name for name in known if name.endswith("broken")]
        self.assertEqual(known[name]["runs"], 4)
        self.assertIn("oh", known[name]["error"])
        app.events.emit("slow")
        self.dealt_with(app)
        self.assertIn("0.1 seconds", app.events.log.handlers()["slow"]["error"])

    def test_adding_and_removing(self):
        found = []
        app = self.app(home=False)

        @app.on("a", name="mine")
        def mine():
            found.append("mine")

        app.events.emit("a")
        self.dealt_with(app)
        self.assertTrue(app.events.remove("mine"))
        self.assertFalse(app.events.remove("mine"))
        app.events.emit("a")
        self.dealt_with(app)
        self.assertEqual(found, ["mine"])
        # Whatever happened while it was away was not meant for it.
        app.on("a", name="mine")(mine)
        app.events.emit("a")
        self.dealt_with(app)
        self.assertEqual(found, ["mine", "mine"])

    def test_switched_off(self):
        found = []
        app = self.app(home=False)
        app.on("a", name="mine")(lambda event: found.append(event.id))
        app.registry.set_enabled("handler", "mine", False)
        app.events.emit("a")
        self.dealt_with(app)
        app.registry.set_enabled("handler", "mine", True)
        app.events.emit("a")
        self.dealt_with(app)
        self.assertEqual(found, [2])

    def test_switched_on_by_another_program(self):
        """Whatever happens after ``hallway enable`` counts, and nothing before."""
        found = []

        def mine(event):
            found.append(event.id)

        registry = Registry(os.path.join(self.base, "registry.db"))
        self.addCleanup(registry.close)
        app = self.app(start=False)
        app.on("a", name="mine")(mine)
        app.start()
        log = self.outside()
        for is_running in (True, False):  # the server, when it is switched on again
            with self.subTest(is_running):
                found.clear()
                registry.set_enabled("handler", "mine", False)
                log.emit("a")
                self.dealt_with(app)
                if not is_running:
                    app.server.stop()
                log.emit("a")
                registry.set_enabled("handler", "mine", True)
                registry.set_enabled("handler", "mine", True)  # once more changes nothing
                expected = [log.emit("a").id, log.emit("a").id]
                if not is_running:
                    app.server.start()
                wait_until(lambda: found[1:], what="both events")
                self.dealt_with(app)
                self.assertEqual(found, expected)

    def test_switched_off_and_on_unnoticed(self):
        """The registry looks as before, but there is something that must not get through."""
        found = []
        registry = Registry(os.path.join(self.base, "registry.db"))
        self.addCleanup(registry.close)
        app = self.app(start=False)
        app.on("a", name="mine")(lambda event: found.append(event.id))
        app.start()
        log = self.outside()
        is_held, may_go_on = threading.Event(), threading.Event()
        app.events.listen(lambda event: is_held.set() or may_go_on.wait(20), "hold")
        with self.subTest("while the server is busy"):
            app.events.emit("hold")
            self.assertTrue(is_held.wait(20))
            registry.set_enabled("handler", "mine", False)
            log.emit("a")
            registry.set_enabled("handler", "mine", True)
            expected = log.emit("a").id
            may_go_on.set()
            self.dealt_with(app)
            self.assertEqual(found, [expected])
        with self.subTest("in the last moment"):
            switches = [False, True]
            handle = Connection.handle_request

            def late(connection, request, sink):
                while switches:
                    registry.set_enabled("handler", "mine", switches.pop(0))
                return handle(connection, request, sink)

            found.clear()
            with mock.patch.object(Connection, "handle_request", late):
                log.emit("a")
                self.dealt_with(app)
                expected = log.emit("a").id
                self.dealt_with(app)
            self.assertEqual((found, switches), ([expected], []))

    def test_a_server_that_starts_while_it_is_off(self):
        found = []
        registry = Registry(os.path.join(self.base, "registry.db"))
        self.addCleanup(registry.close)
        log = self.outside()
        for restarts in (False, True):
            app = self.app(start=False)
            app.on("a", name="mine")(lambda event: found.append(event.id))
            app.start()
            if not restarts:
                registry.set_enabled("handler", "mine", False)
                log.emit("a")
                self.dealt_with(app)
                app.server.stop()
        registry.set_enabled("handler", "mine", True)
        expected = log.emit("a").id
        wait_until(lambda: found, what="the event")
        self.dealt_with(app)
        self.assertEqual(found, [expected])

    def test_handlers_can_use_things(self):
        app = self.app(home=False)
        said = []

        @app.tool
        def say(text: str) -> str:
            """Says something."""
            said.append(text)
            return "done"

        @app.resource("me://name")
        def name():
            return "Ada"

        @app.on("a")
        def greet(ctx, word: str):
            said.append(ctx.call("say", text=f"{word} {ctx.read('me://name')}"))
            ctx.log("said it")

        app.events.emit("a", word="Hello")
        self.dealt_with(app)
        self.assertEqual(said, ["Hello Ada", "done"])
        self.assertLogged("greet: said it", "info")

    def test_what_was_missed(self):
        """Handlers catch up on what has happened while no server was running."""
        found = []

        def note(event):
            found.append((event.name, event.data.get("number")))

        with self.app(start=False) as app:
            app.on("*", name="all")(note)
            app.on("*", name="patient", max_age=None)(lambda: found.append("patient"))
            app.events.emit("tick", number=1)
            self.dealt_with(app)
        self.assertEqual(sorted(found, key=str), [("tick", 1), "patient"])
        found.clear()
        outside = self.outside()
        outside.emit("tick", {"number": 2})
        with sqlite3.connect(os.path.join(self.base, "events", "events.db")) as db:
            db.execute("UPDATE events SET time = time - 7200 WHERE id = 2")
        db.close()
        outside.emit("tick", {"number": 3})
        app = self.app(start=False)
        app.on("*", name="all")(note)
        app.on("*", name="patient", max_age=None)(lambda: found.append("patient"))
        app.on("*", name="new")(lambda: found.append("new"))
        app.start()
        self.dealt_with(app)
        self.assertEqual(sorted(found, key=str), [("tick", 3), "patient", "patient"])

    def test_stopping_in_the_middle(self):
        """An event is never handled twice, and those after it are not lost."""
        found, begun = [], threading.Event()

        def slow(number: int, ctx):
            begun.set()
            found.append(number)
            while number == 1:
                time.sleep(0.01)
                ctx.check()

        app = self.app(start=False)
        app.on("tick", name="slow")(slow)
        app.start()
        for number in (1, 2, 3):
            app.events.emit("tick", number=number)
        self.assertTrue(begun.wait(5))
        app.server.stop(grace=0.05)
        self.assertEqual(found, [1])
        app = self.app(start=False)
        app.on("tick", name="slow")(slow)
        app.start()
        self.dealt_with(app)
        self.assertEqual(found, [1, 2, 3])

    def test_a_restart(self):
        found = []
        app = self.app(home=False)

        @app.on("tick", name="note")
        def note(number):
            found.append(number)

        for number in range(30):
            app.events.emit("tick", number=number)
            if number == 10:
                app.server.restart(grace=1)
        self.dealt_with(app)
        self.assertEqual(found, list(range(30)))

    def test_waiting_between_two_events(self):
        """Nobody believes for a moment that this was the last one."""
        found = []
        app = self.app(home=False)

        @app.on("tick", name="note")
        def note(number):
            found.append(number)

        close = Connection.close

        def slowly(connection, reason=""):
            time.sleep(0.02)
            close(connection, reason)

        with mock.patch.object(Connection, "close", slowly):
            for number in range(5):
                app.events.emit("tick", number=number)
            self.dealt_with(app)
        self.assertEqual(found, list(range(5)))

    def test_too_much_to_do(self):
        """What the server cannot begin now is tried again."""
        found = []
        app = self.app(home=False)

        @app.on("tick", name="note")
        def note(number):
            found.append(number)

        submit = app.server.pool.submit
        busy = [True] * 4
        with (
            mock.patch.object(buses, "_RETRY_SECONDS", 0.01),
            mock.patch.object(
                app.server.pool,
                "submit",
                lambda *a, **k: not (busy and busy.pop()) and submit(*a, **k),
            ),
        ):
            for number in range(3):
                app.events.emit("tick", number=number)
            wait_until(lambda: len(found) == 3)
        self.assertEqual(found, [0, 1, 2])

    def test_nobody_else_can_call_them(self):
        app = self.app(home=False)
        app.on("a", name="mine")(lambda: None)
        with app.client() as client:
            event = Event(1, 0.0, "a", {}).pack()
            with self.assertRaises(RpcError) as caught:
                client.request(inner.HANDLE_EVENT, {"name": "mine", "event": event})
            self.assertEqual(caught.exception.code, jsonrpc.METHOD_NOT_FOUND)
        # Nor does anybody hear about them.
        self.assertNotIn("handler", json.dumps(app.client().connect().capabilities))

    def test_the_server_reports_them(self):
        told = []
        app = self.app(home=False)
        app.server.observe(lambda kind, facts: told.append(facts) if kind == "handler" else None)
        app.on("a", name="mine")(lambda number: 1 / number)
        app.events.emit("a", number=1)
        app.events.emit("a", number=0)
        self.dealt_with(app)
        self.assertEqual(
            [(facts["name"], facts["event"], facts["failed"]) for facts in told],
            [("mine", "a", False), ("mine", "a", True)],
        )
        self.assertGreaterEqual(told[0]["ms"], 0)

    def test_energy(self):
        found = []
        app = self.app(home=False)
        app.on("hallway.power")(lambda event: found.append(event.data))
        app.server.emit("power", {"saving": "the battery is at 9 %", "tight": ""})
        self.dealt_with(app)
        self.assertEqual(found, [{"saving": "the battery is at 9 %", "tight": ""}])


class Sending(BusCase):
    def test_from_tools(self):
        found = []
        app = self.app(home=False)
        app.on("*")(lambda event: found.append((event.name, event.data, event.source)))

        @app.tool
        def ring(ctx) -> str:
            """Rings."""
            ctx.emit("bell.ring", times=2)
            return "Rang."

        @app.tool(read_only=True)
        def look(ctx) -> str:
            """Looks."""
            ctx.emit("bell.look")
            return "Looked."

        with app.client() as client:
            self.assertEqual(client.call_tool("ring")["content"][0]["text"], "Rang.")
            refused = client.call_tool("look")
        self.assertTrue(refused["isError"])
        self.assertIn("only reads", refused["content"][0]["text"])
        self.dealt_with(app)
        self.assertEqual(found, [("bell.ring", {"times": 2}, "test")])

    def test_circles(self):
        """Two handlers that call each other come to an end."""
        found = []
        app = self.app(home=False)

        @app.on("ping")
        def ping(ctx, event):
            found.append(event.depth)
            ctx.emit("pong")

        @app.on("pong")
        def pong(ctx, event):
            found.append(event.depth)
            ctx.emit("ping")

        app.events.emit("ping")
        self.dealt_with(app)
        self.assertEqual(found, list(range(buses.MAX_DEPTH + 1)))
        self.assertLogged("8 events in a row", "warning")

    def test_a_fake_context(self):
        @tool
        def ring(ctx):
            ctx.emit("bell.ring", times=2)

        ctx = FakeContext()
        run(ring, ctx=ctx)
        self.assertEqual(ctx.emitted, [("bell.ring", {"times": 2})])


class Plugins(BusCase):
    LAMP = """
    @on("lamp.*")
    def note(ctx, event):
        with open(ctx.data_dir + "/found.txt", "a") as file:
            file.write(f"{event.name} {event.data.get('number', '')}\\n")
    """

    def found(self, plugin="lamp"):
        try:
            with open(os.path.join(self.base, "data", plugin, "found.txt")) as file:
                return file.read().split("\n")[:-1]
        except FileNotFoundError:
            return []

    def test_from_another_program(self):
        self.write("lamp.py", self.LAMP)
        app = self.app()
        script = f"""
from hallway import EventLog
EventLog({os.path.join(self.base, "events")!r}).emit("lamp.on", {{"number": 1}}, source="script")
        """
        app.events.listen(lambda event: None)  # so that it watches the file
        subprocess.run(python_command(script), check=True)
        wait_until(lambda: self.found() == ["lamp.on 1"], 10)
        self.assertEqual([p["plugin"] for p in app.sandbox.status()], ["lamp.py"])
        self.assertNothingLoggedAbove()

    def test_what_a_plugin_may_send(self):
        self.write(
            "door.py",
            """
            NEEDS = {"events": ["lamp.*"]}

            @tool
            def knock(ctx, event: str) -> str:
                ctx.emit(event, by="door")
                return "sent"
            """,
        )
        self.write("open.py", "@tool\ndef shout(ctx): ctx.emit('lamp.on')")
        self.write("free.py", "NEEDS = {'events': True}\n@tool\ndef say(ctx): ctx.emit('x.y')")
        found = []
        app = self.app()
        app.on("*")(lambda event: found.append((event.name, event.source)))
        with app.client() as client:
            for event in ("lamp.on", "door.open"):
                self.assertEqual(
                    client.call_tool("knock", {"event": event})["content"][0]["text"], "sent"
                )
            refused = client.call_tool("knock", {"event": "window.open"})
            self.assertIn('NEEDS = {"events": ["window.open"]}', str(refused["content"]))
            self.assertIn(
                'NEEDS = {"events": ["lamp.on"]}', str(client.call_tool("shout")["content"])
            )
            self.assertFalse(client.call_tool("say").get("isError"))
        self.dealt_with(app)
        self.assertEqual(found, [("lamp.on", "door"), ("door.open", "door"), ("x.y", "free")])

    def test_changing_a_handler(self):
        path = self.write("lamp.py", self.LAMP)
        app = self.app()
        app.events.emit("lamp.on", number=1)
        self.dealt_with(app)
        self.write("lamp.py", self.LAMP.replace("{event.name}", "new"))
        os.utime(path, (time.time() + 5, time.time() + 5))
        # Otherwise it may take some milliseconds until the server looks again.
        app.registry.refresh(force=True)
        app.events.emit("lamp.on", number=2)
        self.dealt_with(app)
        self.assertEqual(self.found(), ["lamp.on 1", "new 2"])

    def test_a_new_plugin(self):
        """Whoever saves a plugin and sends an event at once expects that it works."""
        app = self.app()
        outside = self.outside()
        outside.emit("lamp.on", {"number": 1})
        time.sleep(0.05)
        self.write("lamp.py", self.LAMP)
        time.sleep(0.02)
        outside.emit("lamp.on", {"number": 2})
        app.registry.refresh(force=True)
        self.dealt_with(app)
        self.assertEqual(self.found(), ["lamp.on 2"])

    def test_two_servers(self):
        """Both have the same plugins, but only one of them calls the handlers."""
        self.write("lamp.py", self.LAMP)
        first, second = self.app(), self.app()
        for app in (first, second):
            app.events.listen(lambda event: None)
        for number in range(6):
            (first, second)[number % 2].events.emit("lamp.on", number=number)
        wait_until(lambda: len(self.found()) == 6, 10)
        self.assertEqual(self.found(), [f"lamp.on {number}" for number in range(6)])
        [worker] = [app for app in (first, second) if app.events._turn is not None]
        other = second if worker is first else first
        worker.server.stop()
        other.events.emit("lamp.on", number=6)
        wait_until(lambda: len(self.found()) == 7, 10)
        self.assertEqual(self.found()[-1], "lamp.on 6")

    def test_taking_over(self):
        """The next server also deals with what the first one has left."""
        self.write("lamp.py", self.LAMP)
        turn = Lock(os.path.join(self.base, "events", "lock"))
        os.makedirs(os.path.dirname(turn.path))
        turn.acquire()
        app = self.app()
        app.events.listen(lambda event: None)
        app.events.emit("lamp.on", number=1)
        self.dealt_with(app)
        self.assertEqual(self.found(), [])
        turn.release()
        self.outside().tell()
        wait_until(lambda: self.found() == ["lamp.on 1"], 10)

    def test_only_having_a_look(self):
        self.write("lamp.py", self.LAMP)
        with self.app(start=False):
            pass
        self.outside().emit("lamp.on", {"number": 1})
        app = self.app(start=False)
        app.events.is_passive = True
        with app:
            self.dealt_with(app)
            self.assertEqual([e.key for e in app.registry.entries("handler")], ["lamp.note"])
        self.assertEqual(self.found(), [])
        self.dealt_with(self.app())
        self.assertEqual(self.found(), ["lamp.on 1"])


class Listening(BusCase):
    def test_from_now_on(self):
        app = self.app()
        found = []
        app.events.emit("a")
        remove = app.events.listen(lambda event: found.append(event.name), "b", "c.*")
        for name in ("a", "b", "c.d"):
            app.events.emit(name)
        self.dealt_with(app)
        self.assertEqual(found, ["b", "c.d"])
        remove()
        remove()
        app.events.emit("b")
        self.dealt_with(app)
        self.assertEqual(found, ["b", "c.d"])
        with self.assertRaises(ToolError):
            app.events.listen(found.append, "a b")

    def test_from_an_earlier_event_on(self):
        app = self.app()
        found = []
        events = [app.events.emit("a", number=number) for number in range(250)]
        app.events.listen(lambda event: found.append(event.data["number"]), last=events[9].id)
        self.dealt_with(app)
        self.assertEqual(found, list(range(10, 250)))

    def test_a_number_that_does_not_exist_yet(self):
        app = self.app()
        app.events.emit("a")
        found = []
        app.events.listen(lambda event: found.append(event.id), last=500)
        self.dealt_with(app)
        self.assertEqual(found, [1])

    def test_a_listener_that_fails(self):
        app = self.app()
        found = []
        app.events.listen(lambda event: 1 / 0)
        app.events.listen(lambda event: found.append(event.name))
        app.events.emit("a")
        self.dealt_with(app)
        self.assertEqual(found, ["a"])
        self.assertLogged("a listener failed", "error")

    def test_before_the_start(self):
        found = []
        self.outside().emit("a")
        app = self.app(start=False)
        app.events.listen(lambda event: found.append(event.name))
        self.outside().emit("b")
        app.start()
        app.events.emit("c")
        self.dealt_with(app)
        self.assertEqual(found, ["c"])


class Sharing(BusCase):
    def test_reading(self):
        app = self.app()
        with app.client() as client:
            self.assertEqual(client.list_resources(), [])
            app.events.share()
            for name in ("lamp.on", "lamp.off", "door.open"):
                app.events.emit(name, by="Ada")

            def read(uri):
                [content] = client.read_resource(uri)
                return [event["name"] for event in json.loads(content["text"])]

            self.assertEqual(read("events://recent"), ["lamp.on", "lamp.off", "door.open"])
            self.assertEqual(read("events://recent/lamp.*"), ["lamp.on", "lamp.off"])
            self.assertEqual(read("events://recent/bell.ring"), [])
            app.events.share("lamp.*")
            self.assertEqual(read("events://recent"), ["lamp.on", "lamp.off"])
            self.assertEqual(read("events://recent/*"), ["lamp.on", "lamp.off"])
            with self.assertRaises(RpcError):
                read("events://recent/door.open")
            app.events.unshare()
            with self.assertRaises(RpcError):
                read("events://recent")

    def test_subscribing(self):
        app = self.app()
        app.events.share("lamp.*")
        uris = ["events://recent", "events://recent/lamp.off"]
        with app.client() as client, client.listen(uris=uris) as subscription:
            app.events.emit("door.open")
            app.events.emit("lamp.on")
            self.assertEqual(subscription.get(5)[1]["uri"], uris[0])
            self.dealt_with(app)
            app.events.emit("lamp.off")
            self.assertEqual({subscription.get(5)[1]["uri"] for _ in uris}, set(uris))
            self.assertIsNone(subscription.get(0.05))

    def test_subscribing_as_a_legacy_client(self):
        app = self.app()
        app.events.share()
        found = []
        options = {"protocol": "2025-06-18", "on_change": lambda method, _: found.append(method)}
        with app.client(**options) as client:
            client.request("resources/subscribe", {"uri": "events://recent/lamp.*"})
            app.events.emit("lamp.on")
            wait_until(lambda: "notifications/resources/updated" in found)

    def test_the_settings(self):
        with open(os.path.join(self.base, "config.json"), "w", encoding="utf-8") as file:
            json.dump({"events": {"share": ["lamp.*"], "keep": 60}}, file)
        app = Hallway.from_home(self.base)
        self.addCleanup(app.server.stop, grace=0.1)
        app.start()
        self.assertEqual(app.events.log.keep, 60)
        with app.client() as client:
            self.assertEqual([r["uri"] for r in client.list_resources()], ["events://recent"])
            with open(os.path.join(self.base, "config.json"), "w", encoding="utf-8") as file:
                file.write("{}")
            self.assertEqual(client.list_resources(), [])
        self.assertEqual(app.events.log.keep, 1000)


class OverHttp(ApiCase):
    def serve(self, **options):
        app = super().serve(Hallway("test", home=self.tempdir(), calls_per_minute=0), **options)
        self.found = []
        app.events.listen(lambda event: self.found.append((event.name, event.data, event.source)))
        return app

    def names(self, reply):
        self.assertEqual(reply.status, 200, reply.body)
        return [event["name"] for event in reply.json["events"]]

    def test_sending(self):
        app = self.serve()
        reply = self.request("POST", "/api/events/lamp.on", {"room": "hall"})
        self.assertEqual((reply.status, reply.json), (200, {"id": 1}))
        self.assertEqual(self.request("POST", "/api/events/lamp.off").json, {"id": 2})
        # Some apps can only send forms.
        kind = {"Content-Type": "application/x-www-form-urlencoded"}
        self.request("POST", "/api/events/lamp.dim", "level=5&room=hall", kind)
        self.assertTrue(app.events.wait(5))
        self.assertEqual(
            self.found,
            [
                ("lamp.on", {"room": "hall"}, "http"),
                ("lamp.off", {}, "http"),
                ("lamp.dim", {"level": "5", "room": "hall"}, "http"),
            ],
        )
        for path, body, text in (
            ("/api/events/a%20b", {}, "cannot be the name of an event"),
            ("/api/events", {}, "say which event"),
            ("/api/events/a", [1], "must be an object"),
            ("/api/events/a", "{", "not JSON"),
        ):
            with self.subTest(path):
                kind = {"Content-Type": "application/json"}
                status, problem = self.request("POST", path, body, kind).problem
                self.assertEqual(status, 400)
                self.assertIn(text, problem)

    def test_reading(self):
        app = self.serve()
        self.assertEqual(self.request("GET", "/api/events").json, {"events": [], "last": 0})
        for name in ("lamp.on", "lamp.off", "door.open"):
            app.events.emit(name)
        reply = self.request("GET", "/api/events")
        self.assertEqual(self.names(reply), ["lamp.on", "lamp.off", "door.open"])
        self.assertEqual(reply.json["last"], 3)
        self.assertEqual(self.names(self.request("GET", "/api/events?limit=1")), ["door.open"])
        self.assertEqual(
            self.names(self.request("GET", "/api/events?after=1&limit=1")), ["lamp.off"]
        )
        self.assertEqual(
            self.names(self.request("GET", "/api/events/lamp.*?after=1")), ["lamp.off"]
        )
        self.assertEqual(
            self.names(self.request("GET", "/api/events?name=door.*,lamp.on")),
            ["lamp.on", "door.open"],
        )
        self.assertEqual(self.request("GET", "/api/events?after=3").json, {"events": [], "last": 3})
        for query in ("after=x", "limit=0", "wait=-1", "name=a%20b"):
            with self.subTest(query):
                self.assertEqual(self.request("GET", f"/api/events?{query}").status, 400)

    def test_waiting(self):
        app = self.serve()
        app.events.emit("a")
        waiting = in_thread(self.request, "GET", "/api/events?wait=10&name=b")
        time.sleep(0.2)
        app.events.emit("a")
        app.events.emit("b")
        reply = waiting()
        self.assertEqual((self.names(reply), reply.json["last"]), (["b"], 3))
        # With a number, nothing is missed in between.
        self.assertEqual(self.names(self.request("GET", "/api/events?wait=10&after=1")), ["a", "b"])
        started = time.monotonic()
        with mock.patch("hallway.events.http._MAX_WAIT_SECONDS", 0.2):
            reply = self.request("GET", "/api/events?wait=500")
        self.assertEqual(reply.json, {"events": [], "last": 3})
        self.assertLess(time.monotonic() - started, 5)
        wait_until(lambda: len(app.events._subscriptions) == 1)

    def test_a_stream(self):
        app = self.serve()
        app.events.emit("a")
        accept = {"Accept": "text/event-stream"}
        stream = self.send("GET", "/api/events?name=a,b.*", headers=accept)
        self.assertEqual(stream.getheader("Content-Type"), "text/event-stream")

        def receive(stream):
            lines = []
            while not lines or lines[-1]:
                line = stream.readline().decode().rstrip("\n")
                if line or lines:
                    lines.append(line)
                if lines and lines[0].startswith(":"):
                    lines = []
            fields = dict(line.split(": ", 1) for line in lines if line)
            return fields["id"], json.loads(fields["data"])["name"]

        wait_until(lambda: len(app.events._subscriptions) == 2)
        for name in ("c", "b.c", "a"):
            app.events.emit(name)
        self.assertEqual([receive(stream) for _ in range(2)], [("3", "b.c"), ("4", "a")])
        # It has lost the connection, and continues where it was.
        self.connection.close()
        stream.close()
        wait_until(lambda: len(app.events._subscriptions) == 1)
        stream = self.send("GET", "/api/events", headers={**accept, "Last-Event-ID": "2"})
        self.assertEqual([receive(stream) for _ in range(2)], [("3", "b.c"), ("4", "a")])

    def test_a_password_is_needed(self):
        self.serve()
        wrong = {"Authorization": "Bearer no"}
        for method in ("GET", "POST"):
            self.assertEqual(self.request(method, "/api/events/a", None, wrong).status, 401)


class Commands(CommandCase):
    PLUGIN = """
    from hallway import on, tool, ToolError

    @on("lamp.*")
    def light(room: str, level: int = 1):
        '''Switches the light on.'''
        if level > 5:
            raise ToolError("Too bright.")
    """

    def setUp(self):
        super().setUp()
        self.addCleanup(self.stop)

    def stop(self):
        background.stop(self.home)

    def test_without_a_server(self):
        self.write("house.py", textwrap.dedent(self.PLUGIN))
        self.assertIn("No handler is waiting for door.open.", self.succeed("emit", "door.open"))
        output = self.succeed("emit", "lamp.on", "room=hall", "level=2")
        self.assertRegex(output, r"^house\.light was called \(\d+ ms\)\n$")
        output, _ = self.fail_with("house.light failed: Too bright.", *self.bright())
        self.fail_with("room", "emit", "lamp.on")
        self.fail_with("cannot be the name of an event", "emit", "a b")
        self.assertEqual(self.succeed("emit", "lamp.on", "room=x", "--no-wait"), "")
        output = self.succeed("events", "--handlers")
        self.assertIn("house.light  for lamp.*\n  called 3 times, failed on ", output)
        # Commands that only have a look leave it alone.
        self.succeed("tools")
        self.assertIn("called 3 times", self.succeed("events", "--handlers"))
        self.assertIn("called", self.succeed("emit", "lamp.off", "room=x"))
        self.assertIn("called 5 times", self.succeed("events", "--handlers"))

    def bright(self):
        return "emit", "lamp.on", "--json", '{"room": "hall", "level": 9}'

    def test_what_has_happened(self):
        self.assertEqual(self.succeed("events"), "")
        self.succeed("emit", "lamp.on", "room=the hall", "level=2", "ok=true", "--source", "me")
        self.succeed("emit", "door.open")
        lines = self.succeed("events").split("\n")
        self.assertRegex(
            lines[0], r"^\d\d:\d\d:\d\d  lamp\.on  room=the hall  level=2  ok=true  \(me\)$"
        )
        self.assertRegex(lines[1], r"^\d\d:\d\d:\d\d  door\.open  \(shell\)$")
        [line] = self.succeed("events", "lamp.*", "--json").splitlines()
        self.assertEqual(json.loads(line)["data"], {"room": "the hall", "level": 2, "ok": True})
        self.assertEqual(len(self.succeed("events", "-n", "1").splitlines()), 1)
        self.fail_with("does not stand for any events", "events", "a b")
        self.assertIn("There are none yet", self.succeed("events", "--handlers"))

    def test_following(self):
        self.succeed("emit", "a")
        program = [sys.executable, os.path.join(ROOT, "hallway"), "events", "-f", "--json"]
        with subprocess.Popen(program, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process:
            self.assertEqual(json.loads(process.stdout.readline())["name"], "a")
            time.sleep(0.2)
            self.succeed("emit", "b")
            self.assertEqual(json.loads(process.stdout.readline())["name"], "b")
            process.send_signal(signal.SIGINT)
            self.assertEqual(process.wait(5), 130)

    def test_with_a_server(self):
        self.write("house.py", textwrap.dedent(self.PLUGIN))
        background.start(self.home)
        self.assertEqual(self.succeed("emit", "lamp.on", "room=hall"), "")
        log = EventLog(os.path.join(self.home, "events"))
        self.addCleanup(log.close)
        wait_until(lambda: log.handlers().get("house.light", {}).get("runs") == 1, 10)
        self.assertIn("Events   1 handler waiting", self.succeed("status"))
        self.assertIn("Clients  0", self.succeed("status"))
        self.succeed("disable", "house.light")
        self.assertIn("switched off", self.succeed("events", "--handlers"))
        self.succeed("emit", "lamp.on", "room=hall")
        self.succeed("enable", "house.light")
        self.succeed("emit", "lamp.off", "room=hall")
        wait_until(lambda: log.handlers()["house.light"]["runs"] == 2, 10)

    def test_check(self):
        self.write("house.py", textwrap.dedent(self.PLUGIN))
        output = self.succeed("check", "house")
        self.assertIn("  house.light(room, [level])\n", output)
        self.assertIn("this happens: lamp.*\n    Switches the light on.", output)

    def test_the_template(self):
        output = self.succeed("new", "visitors", "-t", "event")
        example = re.search(r"Try it:    hallway (.*)", output)[1]
        self.assertIn("visitors.remember was called", self.succeed(*example.split()))
        self.assertRegex(self.succeed("call", "visitors"), r"^[\d-]+ [\d:]+: Ada\n")


class Requests(BusCase):
    """The requests by which handlers are called follow the rules for all others."""

    def test_the_door_is_closed_for_them_too(self):
        """While a server starts again, they wait like clients."""
        app = self.app(home=False)
        states = []
        app.on("a")(lambda: states.append(app.server.state))
        start = app.events.start

        def start_late():
            app.events.emit("a")
            start()

        with mock.patch.object(app.events, "start", start_late):
            app.server.restart(grace=1)
        self.dealt_with(app)
        self.assertEqual(states, ["running"])


if __name__ == "__main__":
    unittest.main()
