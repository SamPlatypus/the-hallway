"""Stage 7: plugging devices, programs and services into the server."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
import threading
import time
import unittest
from typing import Annotated, ClassVar, Literal
from unittest import mock

from hallway import (
    ConfigError,
    Connector,
    Context,
    Field,
    Hallway,
    ToolError,
    on,
    prompt,
    resource,
    tool,
)
from hallway.connectors import kinds, manager
from hallway.connectors.base import read_settings, settings_of
from hallway.errors import NotFound
from hallway.kit.hints import HintError
from hallway.testing import FakeContext, plug, run

from .support import ROOT, ServerCase, in_thread, python_command, wait_until
from .test_06_config import HomeCase


class Lamp(Connector):
    """The lamp in my room."""

    sends = ("changed",)

    address: Annotated[str, Field("Where it is in the network")]
    key: str = ""
    levels: list[int] = [1, 2]

    #: What happened to all lamps, in order.
    history: ClassVar[list[str]] = []

    def note(self, what):
        self.history.append(f"{self.name} {what}")

    def open(self):
        self.note("open")
        if self.address == "nowhere":
            raise ConnectionRefusedError(111, "Connection refused")
        self.is_on = False
        self.changed = threading.Event()

    @tool(destructive=False)
    def switch(self, on: bool) -> str:
        """Turns the lamp on or off."""
        self.is_on = on
        self.changed.set()
        return f"It is {'on' if on else 'off'}."

    def _rooms(self):
        return ["kitchen", "bath"]

    @resource("state/{room}", index=_rooms)
    def state(self, room: str) -> dict:
        """Its state"""
        return {"on": self.is_on, "room": room}

    @prompt
    def mood(self, name: str) -> str:
        """A mood"""
        return f"Make it {name} with {self.name}"

    @on("evening")
    def evening(self):
        self.is_on = True

    def watch(self):
        while not self.wait(0):
            if self.changed.wait(0.02):
                self.changed.clear()
                self.emit("changed", on=self.is_on)

    def close(self):
        self.note("close")


class ConnectorCase(ServerCase):
    def setUp(self):
        super().setUp()
        Lamp.history.clear()

    def app(self, start=True, **options):
        options = {"governor": False, "resource_tools": False, "calls_per_minute": 0, **options}
        app = Hallway("x", **options)
        self.addCleanup(app.stop)
        if start:
            app.start()
        return app

    def ask(self, app, **options):
        return self.client(app.server, **options)

    def text(self, client, tool, /, **arguments):
        result = client.call_tool(tool, arguments)
        self.assertFalse(result["isError"], result)
        return "\n".join(block.get("text", block["type"]) for block in result["content"])

    def complaint(self, client, tool, /, **arguments):
        result = client.call_tool(tool, arguments)
        self.assertTrue(result["isError"], result)
        return result["content"][0]["text"]

    def names(self, client):
        return [each["name"] for each in client.list_tools()]


class Settings(unittest.TestCase):
    def test_checked_and_converted(self):
        lamp = Lamp(address="here", levels=["3"])
        self.assertEqual((lamp.address, lamp.key, lamp.levels), ("here", "", [3]))
        first, second = Lamp(address="a"), Lamp(address="b")
        first.levels.append(5)
        self.assertEqual((second.levels, Lamp.levels), ([1, 2], [1, 2]))
        self.assertEqual(settings_of(Lamp).schema["required"], ["address"])

    def test_what_is_wrong(self):
        for given, problem in (
            ({}, "address is missing: Where it is in the network"),
            ({"adress": "x"}, "there is no setting adress. Did you mean address?"),
            ({"address": "x", "colour": 1}, "no setting colour. There are: address, key, levels"),
            ({"address": {"a": 1}}, "address"),
        ):
            with self.subTest(given), self.assertRaisesRegex(ConfigError, problem):
                Lamp(**given)

    def test_more_kinds_of_settings(self):
        class Base(Connector):
            place: str = "hall"

        class Many(Base):
            _hidden: int = 1
            shared: ClassVar[int] = 5
            mode: Literal["a", "b"] = "a"
            timeout = 7.0  # not a setting, but what every connector has

        self.assertEqual(set(settings_of(Many).schema["properties"]), {"place", "mode"})
        self.assertEqual(Many(place="x").place, "x")
        self.assertEqual(settings_of(Base).schema["properties"].keys(), {"place"})
        with self.assertRaisesRegex(ConfigError, "mode"):
            Many(mode="c")

        class Wrong(Connector):
            open: str = ""

        with self.assertRaisesRegex(HintError, "a setting cannot be called open"):
            Wrong()

        class Unknown(Connector):
            thing: Nothing  # noqa: F821

        with self.assertRaisesRegex(HintError, "uses a name that is not defined"):
            Unknown()

    def test_no_settings(self):
        class Plain(Connector):
            pass

        self.assertEqual(read_settings(Plain, {}), {})
        with self.assertRaisesRegex(ConfigError, "there is no setting x$"):
            Plain(x=1)


class Names(ConnectorCase):
    def test_everything_gets_the_name_in_front(self):
        app = self.app()
        app.connectors.plug("lamp", Lamp(address="here"))
        app.connectors.plug("bed-room", Lamp, address="there", idle_seconds=0)
        client = self.ask(app)
        self.assertEqual(self.names(client), ["bed_room_switch", "lamp_switch"])
        self.assertEqual(
            [each["uri"] for each in client.list_resources()],
            [
                f"{name}://state/{room}"
                for name in ("bed-room", "lamp")
                for room in ("kitchen", "bath")
            ],
        )
        self.assertEqual(
            [each["name"] for each in client.list_prompts()], ["bed_room_mood", "lamp_mood"]
        )
        self.assertEqual(
            [entry.key for entry in app.registry.entries("handler")],
            ["bed-room.evening", "lamp.evening"],
        )
        self.assertEqual(self.text(client, "bed_room_switch", on=True), "It is on.")
        [contents] = client.read_resource("bed-room://state/bath")
        self.assertEqual(json.loads(contents["text"]), {"on": True, "room": "bath"})
        [contents] = client.read_resource("lamp://state/bath")
        self.assertEqual(json.loads(contents["text"])["on"], False)
        message = client.get_prompt("lamp_mood", {"name": "cosy"})["messages"][0]
        self.assertEqual(message["content"]["text"], "Make it cosy with lamp")

    def test_full_names(self):
        for given, expected in (
            (("lamp", "switch"), "lamp_switch"),
            (("bed-room", "switch"), "bed_room_switch"),
            (("lamp", "lamp"), "lamp"),
            (("lamp", "Lamp_on"), "Lamp_on"),
            (("lamp", "lamps"), "lamp_lamps"),
            (("bed-room", "bed-room-on"), "bed-room-on"),
            (("lamp", "switch", ""), "switch"),
            (("lamp", "switch", "my."), "my.switch"),
        ):
            with self.subTest(given):
                self.assertEqual(manager.full_name(*given), expected)
        for given, expected in (
            (("lamp", "state"), "lamp://state"),
            (("My_Lamp", "a/b"), "my-lamp://a/b"),
            (("5th", "x"), "x-5th://x"),
            (("lamp", "file:///x"), "file:///x"),
        ):
            with self.subTest(given):
                self.assertEqual(manager.full_address(*given), expected)

    def test_every_tool_does_its_own_work(self):
        """All of them once did the work of the last one."""

        class Many(Connector):
            pass

        def make(number):
            def function() -> int:
                """Tells its number."""
                return number

            return tool(name=f"number_{number}")(function)

        many = Many()
        many.add(*(make(number) for number in range(5)))
        app = self.app()
        app.connectors.plug("many", many)
        client = self.ask(app)
        for number in range(5):
            self.assertEqual(self.text(client, f"many_number_{number}"), str(number))

    def test_choosing_tools(self):
        class Box(Connector):
            optional = ("open_lid",)

            @tool
            def look(self) -> str:
                """Looks inside."""
                return "empty"

            @tool
            def open_lid(self) -> str:
                """Opens it."""
                return "open"

            @prompt
            def ask(self) -> str:
                return "?"

            @resource("inside")
            def inside(self) -> str:
                return "nothing"

        def offered(**settings):
            app = self.app()
            app.connectors.plug("box", Box, **settings)
            client = self.ask(app)
            return {tool["name"]: tool["description"] for tool in client.list_tools()}, client

        self.assertEqual(offered()[0].keys(), {"box_look"})
        self.assertEqual(offered(also=["open_lid"])[0].keys(), {"box_look", "box_open_lid"})
        self.assertEqual(offered(also=["box_open_lid"])[0].keys(), {"box_look", "box_open_lid"})
        self.assertEqual(offered(tools=["open_lid"])[0], {"box_open_lid": "Opens it."})
        self.assertEqual(offered(tools=["box_look"], prefix="b.")[0], {})
        self.assertLogged("there is no tool box_look", "warning")
        self.assertEqual(
            offered(tools={"look": "Peeks.", "open_lid": ""}, prefix="")[0],
            {"look": "Peeks.", "open_lid": "Opens it."},
        )
        found, client = offered(tools=[], prompts=False, resources=False)
        self.assertEqual((found, client.list_prompts(), client.list_resources()), ({}, [], []))
        with self.assertRaises(Exception) as caught:
            client.read_resource("box://inside")
        self.assertIn("There is no box://inside", str(caught.exception))

    def test_names_that_cannot_be_used(self):
        app = self.app(start=False)
        for name in ("", "a b", "-a", "a.b", "x" * 41, "é"):
            with self.subTest(name), self.assertRaisesRegex(ConfigError, "Such as: my-lamp"):
                app.connectors.plug(name, Lamp, address="x")
        app.connectors.plug("lamp", Lamp, address="x")
        with self.assertRaisesRegex(ConfigError, "lamp is plugged in already"):
            app.connectors.plug("lamp", Lamp, address="y")
        lamp = app.connectors.get("lamp")
        with self.assertRaisesRegex(ConfigError, "is plugged in already"):
            app.connectors.plug("other", lamp)
        with self.assertRaisesRegex(ConfigError, "key belongs to the connector itself"):
            app.connectors.plug("other", Lamp(address="x"), key="k")
        with self.assertRaisesRegex(ConfigError, "timeout"):
            app.connectors.plug("other", Lamp, address="x", timeout=0)

    def test_init_without_super(self):
        class Forgetful(Connector):
            def __init__(self):
                pass

        with self.assertRaisesRegex(TypeError, r"has to call super\(\).__init__\(\)"):
            self.app(start=False).connectors.plug("x", Forgetful())

    def test_things_that_cannot_be_added(self):
        with self.assertRaisesRegex(TypeError, "neither a function nor"):
            Lamp(address="x").add(5)


class Life(ConnectorCase):
    """Opening, closing, and what happens if something fails."""

    def quick(self, **times):
        """Do not wait as long as in real life."""
        for name, seconds in times.items():
            patch = mock.patch.object(manager, name, seconds)
            patch.start()
            self.addCleanup(patch.stop)

    def test_a_whole_life(self):
        app = self.app(start=False)
        lamp = app.connectors.plug("lamp", Lamp, address="here")
        self.assertEqual(Lamp.history, [])
        seen = []
        app.on("*.changed")(lambda event: seen.append((event.name, event.data, event.source)))
        app.start()
        client = self.ask(app)
        self.text(client, "lamp_switch", on=True)
        wait_until(lambda: seen, what="an event")
        self.assertEqual(seen, [("lamp.changed", {"on": True}, "lamp")])
        self.text(client, "lamp_switch", on=False)
        app.events.emit("evening")
        wait_until(lambda: lamp.is_on, what="the handler")
        status = app.connectors.status()["lamp"]
        self.assertEqual((status["kind"], status["state"]), ("Lamp", "open"))
        self.assertEqual(status["sends"], ["lamp.changed"])
        self.assertEqual(status["offers"]["tools"], ["lamp_switch"])
        app.stop()
        self.assertEqual(Lamp.history, ["lamp open", "lamp close"])
        self.assertNothingLoggedAbove()
        app.start()  # it can be used again
        self.assertEqual(self.text(self.ask(app), "lamp_switch", on=True), "It is on.")
        self.assertTrue(app.connectors.unplug("lamp"))
        self.assertFalse(app.connectors.unplug("lamp"))
        self.assertEqual(self.names(self.ask(app)), [])
        self.assertEqual(Lamp.history, ["lamp open", "lamp close"] * 2)

    def test_the_first_use_opens_it(self):
        class Quiet(Lamp):
            def watch(self):
                raise AssertionError("it does not watch")

            watches = False

        app = self.app()
        app.connectors.plug("quiet", Quiet, address="here")
        wait_until(lambda: Lamp.history, what="the first look at what it offers")
        client = self.ask(app)
        self.assertEqual(self.text(client, "quiet_switch", on=True), "It is on.")
        self.assertEqual(Lamp.history, ["quiet open"])
        self.assertNotIn("sends", app.connectors.status()["quiet"])

    def test_a_device_without_power(self):
        self.quick(RETRY_SECONDS=0.05, _PAUSE_SECONDS=0.05)
        app = self.app()
        lamp = app.connectors.plug("lamp", Lamp, address="nowhere")
        client = self.ask(app)
        self.assertEqual(self.names(client), ["lamp_switch"])
        self.assertEqual(
            self.complaint(client, "lamp_switch", on=True),
            "lamp cannot be used: Connection refused",
        )
        self.assertEqual(app.connectors.status()["lamp"]["state"], "failed")
        self.assertEqual(app.connectors.problems(), {"connectors.lamp": "lamp: Connection refused"})
        # Lists do not wait for it, but mention what they can.
        started = time.monotonic()
        client.list_resources()
        self.assertLess(time.monotonic() - started, 1)
        warnings = [each for each in self.log if each[0] == "warning"]
        self.assertEqual(warnings.count(("warning", "lamp", "Connection refused")), 1)
        lamp.address = "here"
        self.assertEqual(self.text(client, "lamp_switch", on=True), "It is on.")
        self.assertLogged("it works again", "info")
        self.assertEqual(app.connectors.problems(), {})

    def test_a_failure_nobody_has_expected(self):
        self.quick(_PAUSE_SECONDS=0.02)

        class Moody(Lamp):
            fails = True

            def watch(self):
                if self.fails:
                    self.fails = False
                    raise ZeroDivisionError("oh")
                super().watch()

        app = self.app()
        app.connectors.plug("moody", Moody, address="here")
        wait_until(lambda: Lamp.history.count("moody open") == 2, what="another try")
        self.assertLogged("ZeroDivisionError: oh", "warning")
        self.assertEqual(Lamp.history[:3], ["moody open", "moody close", "moody open"])
        self.assertEqual(self.text(self.ask(app), "moody_switch", on=True), "It is on.")

    def test_slow_to_start(self):
        ready = threading.Event()

        class Slow(Connector):
            start_seconds = 0.1
            tries: ClassVar[list[int]] = []

            def open(self):
                self.tries.append(1)
                ready.wait(5)

            @tool
            def hello(self) -> str:
                return "hello"

        app = self.app()
        app.connectors.plug("slow", Slow)
        client = self.ask(app)
        self.assertIn("still starting", self.complaint(client, "slow_hello"))
        self.assertEqual(app.connectors.status()["slow"]["state"], "starting")
        ready.set()
        wait_until(lambda: app.connectors.status()["slow"]["state"] == "open")
        self.assertEqual(self.text(client, "slow_hello"), "hello")
        self.assertEqual(Slow.tries, [1])

    def test_closed_if_nobody_uses_it(self):
        class Busy(Lamp):
            watches = False
            needed = False

            def is_needed(self):
                return self.needed

        app = self.app()
        busy = app.connectors.plug("busy", Busy, address="here", idle_seconds=0.1)
        client = self.ask(app)
        self.text(client, "busy_switch", on=True)
        wait_until(lambda: Lamp.history == ["busy open", "busy close"], what="the end of it")
        self.assertEqual(app.connectors.status()["busy"]["state"], "ready")
        busy.needed = True
        self.text(client, "busy_switch", on=True)
        time.sleep(0.4)
        self.assertEqual(Lamp.history, ["busy open", "busy close", "busy open"])
        busy.needed = False
        wait_until(lambda: len(Lamp.history) == 4, what="the end of it")

    def test_a_connection_that_dies(self):
        class Mortal(Lamp):
            watches = False
            alive = True

            def is_alive(self):
                return self.alive

        app = self.app()
        mortal = app.connectors.plug("mortal", Mortal, address="here")
        client = self.ask(app)
        self.text(client, "mortal_switch", on=True)
        mortal.alive = False
        opened = threading.Event()
        with mock.patch.object(
            Mortal,
            "open",
            lambda self: (opened.set(), setattr(self, "alive", True), Lamp.open(self)),
        ):
            self.text(client, "mortal_switch", on=True)
        self.assertTrue(opened.is_set())
        self.assertEqual(Lamp.history, ["mortal open", "mortal close", "mortal open"])

    def test_tools_that_come_and_go(self):
        class Shop(Connector):
            def open(self):
                self.add(self.first)

            def first(self) -> str:
                """The first."""
                return "1"

        def second() -> str:
            """The second."""
            return "2"

        app = self.app()
        shop = app.connectors.plug("shop", Shop)
        client = self.ask(app)
        wait_until(lambda: self.names(client) == ["shop_first"], what="the first tool")
        self.assertEqual(self.text(client, "shop_first"), "1")
        changes = []
        subscription = client.listen(tools=True, on_event=lambda *what: changes.append(what))
        self.addCleanup(subscription.close)
        shop.add(tool(second))
        self.assertEqual(self.names(client), ["shop_first", "shop_second"])
        self.assertEqual(self.text(client, "shop_second"), "2")
        shop.remove("second")
        self.assertEqual(self.names(client), ["shop_first"])
        shop.offer([second])
        self.assertEqual(self.names(client), ["shop_second"])
        wait_until(lambda: len(changes) >= 1, what="news")

    def test_something_new_before_it_counts_as_open(self):
        """Another thread of it may be faster than the one that opens it."""

        def second() -> str:
            """The second."""
            return "2"

        for is_right, expected in ((True, ["lamp_second"]), (False, [])):
            with self.subTest(is_right):
                Lamp.history.clear()
                publish, looks = manager.Plug.publish, []

                def and_then(plug, is_right=is_right, publish=publish, looks=looks):
                    publish(plug)
                    if Lamp.history and not looks:  # it was opened, and its tools are known
                        looks.append(plug.is_open)
                        plug.connector.add(second)
                        if not is_right:
                            [item] = plug.connector.added()
                            item.definition = lambda: {"name": "no name"}

                app = self.app()
                with mock.patch.object(manager.Plug, "publish", and_then):
                    app.connectors.plug("lamp", Lamp, address="here")
                    state = app.connectors.status
                    wait_until(lambda state=state: state()["lamp"]["state"] == "open")
                self.assertEqual(looks, [False])
                self.assertEqual(self.names(self.ask(app)), [*expected, "lamp_switch"])
        self.assertLogged("it offers something that cannot be used")

    def test_following_a_resource(self):
        class Meter(Connector):
            watches = False
            wanted: ClassVar[list[set[str]]] = []

            @resource("power")
            def power(self) -> str:
                return "5"

            def follow(self, uris):
                self.wanted.append(uris)

        app = self.app()
        meter = app.connectors.plug("meter", Meter, idle_seconds=0.05)
        client = self.ask(app)
        client.read_resource("meter://power")
        seen = []
        subscription = client.listen(
            uris=["meter://power"], on_event=lambda *what: seen.append(what)
        )
        wait_until(lambda: Meter.wanted == [{"meter://power"}], what="the interest")
        time.sleep(0.2)
        # It may have changed before the connector knew that somebody is interested.
        self.assertEqual([params["uri"] for _, params in seen], ["meter://power"])
        self.assertEqual(app.connectors.status()["meter"]["state"], "open")
        meter.updated("meter://power")
        wait_until(lambda: len(seen) == 2, what="the news")
        subscription.close()
        wait_until(lambda: Meter.wanted[-1] == set(), what="the end of the interest")

    def test_a_time_limit(self):
        class Sleepy(Connector):
            @tool
            def nap(self) -> str:
                """Sleeps."""
                time.sleep(5)
                return "?"

        app = self.app()
        app.connectors.plug("sleepy", Sleepy, timeout=0.1)
        started = time.monotonic()
        self.assertIn("0.1 s", self.complaint(self.ask(app), "sleepy_nap"))
        self.assertLess(time.monotonic() - started, 3)

    def test_coroutines(self):
        class Modern(Connector):
            async def open(self):
                self.ready = True

            @tool
            async def ask(self) -> str:
                """Answers."""
                return f"ready: {self.ready}"

        app = self.app()
        app.connectors.plug("modern", Modern)
        self.assertEqual(self.text(self.ask(app), "modern_ask"), "ready: True")

    def test_its_own_folder_and_shared_files(self):
        folder = self.tempdir()
        with open(os.path.join(folder, "todo.md"), "w") as file:
            file.write("x")

        class Keeper(Connector):
            @tool
            def where(self, name: str) -> str:
                """Finds a file."""
                return self.shared_file(name)

        home = os.path.join(self.tempdir(), "home")
        app = self.app(start=False, home=home)
        app.share.folder(folder, name="notes")
        keeper = app.connectors.plug("keeper", Keeper)
        app.start()
        self.assertEqual(keeper.data_dir, os.path.join(home, "data", "_connectors", "keeper"))
        self.assertTrue(os.path.isdir(keeper.data_dir))
        client = self.ask(app)
        self.assertEqual(
            os.path.realpath(self.text(client, "keeper_where", name="notes/todo.md")),
            os.path.realpath(os.path.join(folder, "todo.md")),
        )
        self.assertIn("There is no", self.complaint(client, "keeper_where", name="notes/no.md"))
        self.assertIn("not in the folder", self.complaint(client, "keeper_where", name="../x"))
        with self.assertRaises(NotFound):
            Keeper().shared_file("x")
        self.assertEqual(Keeper().data_dir, "")

    def test_the_first_and_the_last_event(self):
        """A connector may be quicker than the rest of the server."""

        class Quick(Connector):
            def watch(self):
                self.emit("hello")

            def close(self):
                self.emit("bye")

        app = self.app(start=False, home=os.path.join(self.tempdir(), "home"))
        seen, heard = [], []
        app.events.listen(lambda event: seen.append(event.name), "quick.*")
        app.on("quick.*")(lambda event: heard.append(event.name))
        begin = app.events.start

        def slowly():
            time.sleep(0.1)
            begin()

        app.events.start = slowly
        app.connectors.plug("quick", Quick())
        app.start()
        wait_until(lambda: seen == heard == ["quick.hello"])
        app.stop()  # when nobody is called any more
        app.start()
        wait_until(lambda: seen == heard == ["quick.hello", "quick.bye", "quick.hello"])

    def test_events_need_a_plug(self):
        with self.assertRaisesRegex(Exception, "before it is plugged in"):
            Lamp(address="x").emit("changed")
        self.assertEqual(repr(Lamp(address="x")), "<Lamp (not plugged in)>")


class Kinds(ServerCase):
    def folder(self, **files):
        path = self.tempdir()
        for name, text in files.items():
            with open(os.path.join(path, f"{name}.py"), "w", encoding="utf-8") as file:
                file.write(textwrap.dedent(text))
        return path

    def test_the_settings_say_what_it_is(self):
        folder = self.folder(oven="from hallway import Connector\nclass Oven(Connector): pass")
        for name, settings, kind in (
            ("x", {"command": "a"}, "mcp"),
            ("x", {"url": "http://a"}, "mcp"),
            ("x", {"serverUrl": "http://a"}, "mcp"),
            ("x", {"socket": "a"}, "mcp"),
            ("x", {"url": "http://a", "requests": {}}, "web"),
            ("x", {"url": "http://a", "openapi": "/a"}, "web"),
            ("x", {"run": "ls"}, "program"),
            ("x", {"use": "lamps:Lamp"}, "lamps:Lamp"),
            ("phone", {}, "phone"),
            ("oven", {"heat": 5}, "oven"),
        ):
            with self.subTest(settings):
                self.assertEqual(kinds.kind_of(name, settings, folder), kind)
        with self.assertRaisesRegex(ConfigError, "it is not clear what it is.*clock, oven"):
            kinds.kind_of("x", {}, folder)

    def test_all_that_come_with_it(self):
        for kind in kinds.KINDS:
            with self.subTest(kind):
                cls, file = kinds.find(kind)
                self.assertEqual(file, "")
                self.assertFalse(vars(cls).get("abstract", False))
                for name, schema in settings_of(cls).schema["properties"].items():
                    if name not in ("serverUrl", "httpUrl"):
                        self.assertIn("description", schema, name)

    def test_files_of_the_user(self):
        folder = self.folder(
            oven='''
                from hallway import Connector
                class Helper: pass
                class Oven(Connector):
                    """Bakes bread.

                    And more."""
            ''',
            two='''
                """Two things."""
                from hallway import Connector
                class Two(Connector): pass
                class Other(Connector): pass
            ''',
            many="from hallway import Connector\nclass A(Connector): pass\nclass B(Connector): pass",
            none="from hallway import Connector",
            broken="import nothing_like_this",
            wrong="class (",
            test_oven="",
            _shared="",
        )
        found = kinds.available(folder)
        self.assertEqual(found["oven"], "Bakes bread.")
        self.assertEqual(found["two"], "Two things.")
        self.assertEqual(found["wrong"], "(cannot be read)")
        self.assertNotIn("test_oven", found)
        self.assertNotIn("_shared", found)
        cls, file = kinds.find("oven", folder)
        self.assertEqual((cls.__name__, file), ("Oven", os.path.join(folder, "oven.py")))
        self.assertEqual(kinds.find("two", folder)[0].__name__, "Two")
        for kind, problem in (
            ("many", "contains more than one class that derives"),
            ("none", "contains no class that derives"),
            ("broken", "broken.py cannot be loaded: .*nothing_like_this"),
            ("wrong", "wrong.py cannot be loaded: .*line 1"),
            ("ovn", "there is no kind of connector called ovn"),
            ("foldr", "Did you mean folder"),
            ("json:JSONEncoder", "is not a class that derives from"),
            ("json:Nothing", "json:Nothing cannot be loaded"),
            ("nothing_like_this:X", "cannot be loaded"),
        ):
            with self.subTest(kind), self.assertRaisesRegex(ConfigError, problem):
                kinds.find(kind, folder)


class FromTheSettings(HomeCase):
    SOURCE = '''
        from hallway import Connector, tool

        class Echo(Connector):
            """Says it again."""

            word: str = "hello"

            def open(self):
                with open(self.data_dir + "/opened", "a") as file:
                    file.write("x")
                self.notes["count"] = self.notes.get("count", 0) + 1

            @tool
            def say(self) -> str:
                """Says it."""
                return VERSION + self.word
    '''

    def write_kind(self, name="echo", version="1 "):
        os.makedirs(self.home.connectors, exist_ok=True)
        path = os.path.join(self.home.connectors, f"{name}.py")
        source = textwrap.dedent(self.SOURCE).replace("VERSION", repr(version))
        with open(path, "w", encoding="utf-8") as file:
            file.write(source)
        os.utime(path, (time.time() + len(version), time.time() + len(version)))

    def opened(self, name="echo"):
        try:
            with open(os.path.join(self.home.data, "_connectors", name, "opened")) as file:
                return len(file.read())
        except FileNotFoundError:
            return 0

    def say(self, app, name="echo_say"):
        with app.client() as client:
            return client.call_tool(name, {})["content"][0]["text"]

    def test_following_the_settings(self):
        self.write_kind()
        self.configure(connectors={"echo": True, "other": {"use": "echo", "word": "$WORD"}})
        with mock.patch.dict(os.environ, {"WORD": "bye"}):
            app = self.app()
            self.assertEqual(self.say(app), "1 hello")
            self.assertEqual(self.say(app, "other_say"), "1 bye")
        self.assertEqual(app.manifest.problems, {})
        off = {"disabled": True, "run": "x"}
        self.configure(builtin=False, connectors={"echo": {"word": "ho"}, "nothing": off})
        with app.client() as client:
            self.assertEqual([each["name"] for each in client.list_tools()], ["echo_say"])
        self.assertEqual(self.say(app), "1 ho")
        self.assertEqual(app.connectors.status()["nothing"], {"kind": "program", "state": "off"})

    def test_what_cannot_be_used(self):
        self.write_kind()
        self.configure(
            connectors={
                "echo": {"wrd": "x"},
                "a b": True,
                "unclear": {},
                "secret": {"use": "echo", "word": "$NO_SUCH_VARIABLE"},
                "clock": {"at": "25:00"},
            }
        )
        app = self.app()
        problems = app.manifest.problems
        self.assertEqual(
            sorted(problems),
            ["connectors.a b", "connectors.clock", "connectors.secret", "connectors.unclear"],
        )
        self.assertIn("hallway secret NO_SUCH_VARIABLE", problems["connectors.secret"])
        self.assertIn("25:00", problems["connectors.clock"])
        # Other programs may have more settings for the same thing.
        self.assertEqual(self.say(app), "1 hello")
        self.assertLogged("there is no setting wrd. Did you mean word?", "info")
        self.assertEqual(app.connectors.status()["clock"]["state"], "failed")

    def test_known_without_opening(self):
        self.write_kind()
        self.configure(connectors={"echo": {"word": "hi"}})
        app = self.app()
        self.assertEqual(self.say(app), "1 hi")
        self.assertEqual(self.opened(), 1)
        app.stop()
        app = self.app()
        self.assertEqual(app.connectors.status()["echo"]["state"], "ready")
        self.assertEqual(app.connectors.status()["echo"]["offers"], {"tools": ["echo_say"]})
        time.sleep(0.1)
        self.assertEqual(self.opened(), 1)
        self.assertEqual(self.say(app), "1 hi")
        self.assertEqual(app.connectors.get("echo").notes, {"count": 2})
        app.stop()
        self.write_kind(version="new ")
        app = self.app()
        wait_until(lambda: self.opened() == 3, what="a look at what the new one offers")
        self.assertEqual(self.say(app), "new hi")

    def test_a_changed_file(self):
        self.write_kind()
        self.configure(connectors={"echo": True})
        app = self.app()
        self.assertEqual(self.say(app), "1 hello")
        self.write_kind(version="22 ")
        wait_until(lambda: self.say(app) == "22 hello", what="the new version")
        path = os.path.join(self.home.connectors, "echo.py")
        with open(path, "w") as file:
            file.write("class (")
        os.utime(path, (time.time() + 60, time.time() + 60))
        self.assertEqual(self.say(app), "22 hello")
        wait_until(app.connectors.problems, what="a complaint")
        self.assertEqual(self.say(app), "22 hello")

    def test_a_name_that_the_application_has(self):
        self.write_kind()
        app = self.app(start=False)
        app.connectors.plug("echo", Lamp, address="here")
        app.start()
        self.configure(connectors={"echo": True})
        with app.client() as client:
            self.assertIn("echo_switch", [each["name"] for each in client.list_tools()])
        self.assertLogged("echo: the application has something else with this name", "warning")

    def test_only_one_server_watches(self):
        with open(os.path.join(self.tempdir(), "x"), "w"):
            pass
        os.makedirs(self.home.connectors, exist_ok=True)
        with open(os.path.join(self.home.connectors, "ticker.py"), "w") as file:
            file.write(
                textwrap.dedent('''
                import os
                from hallway import Connector

                class Ticker(Connector):
                    """Ticks."""

                    def watch(self):
                        while not self.wait(0.02):
                            self.emit("tick", pid=os.getpid())
                ''')
            )
        self.configure(connectors={"ticker": True})
        first = self.app()
        code = f"""
            import time
            from hallway import Hallway
            app = Hallway.from_home({self.home.path!r}, governor=False)
            with app:
                print("ready", flush=True)
                time.sleep(20)
        """
        other = subprocess.Popen(
            python_command(textwrap.dedent(code)), stdout=subprocess.PIPE, text=True, cwd=ROOT
        )
        self.addCleanup(other.stdout.close)
        self.addCleanup(other.wait)
        self.addCleanup(other.kill)
        self.assertEqual(other.stdout.readline(), "ready\n")
        wait_until(lambda: first.events.log.last_id() > 5, what="ticks")

        def pids(after=0):
            return {event.data["pid"] for event in first.events.log.after(after)}

        time.sleep(0.2)
        self.assertEqual(pids(), {os.getpid()})
        last = first.events.log.last_id()
        first.connectors.unplug("ticker")  # as if the first server had ended
        wait_until(lambda: other.pid in pids(last), what="the other one to take over")


class Testing(ServerCase):
    """The helper for the tests of people who write connectors."""

    def test_a_connector(self):
        with plug(Lamp, address="here", key="k") as lamp:
            self.assertEqual(lamp.connector.key, "k")
            self.assertEqual(lamp.run("switch", on="yes").text, "It is on.")
            self.assertEqual(lamp.wait_for("changed").data, {"on": True})
            self.assertEqual(lamp.run("lamp_switch", on=False).text, "It is off.")
            self.assertEqual(lamp.wait_for("lamp.changed").data, {"on": False})
            self.assertTrue(lamp.run("switch").is_error)
            with self.assertRaisesRegex(AssertionError, "there was no lamp.changed.*only: lamp.c"):
                lamp.wait_for("changed", 0.01)
            self.assertEqual(json.loads(lamp.read("state/bath").text)["on"], False)
            lamp.emit("evening")
            self.assertEqual(json.loads(lamp.read("lamp://state/bath").text)["on"], True)
            folder = lamp.connector.data_dir
            self.assertTrue(os.path.isdir(folder))
        self.assertFalse(os.path.exists(folder))

    def test_one_that_does_not_work(self):
        with self.assertRaisesRegex(ConfigError, "address is missing"):
            plug(Lamp)
        plugged = plug(Lamp(address="nowhere"))
        with self.assertRaisesRegex(ToolError, "Connection refused"), plugged:
            self.fail("it was opened")

    def test_questions(self):
        class Careful(Connector):
            @tool
            def erase(self, ctx: Context) -> str:
                """Erases it."""
                return "gone" if ctx.confirm("Really?") else "still there"

        with plug(Careful) as careful:
            for answer, text in ((True, "gone"), (None, "still there")):
                ctx = FakeContext(answers=[answer])
                self.assertEqual(run(careful.connector.erase, ctx=ctx).text, text)


class Together(ConnectorCase):
    def test_many_at_the_same_time(self):
        """Calls from several threads open it only once."""

        class Slow(Lamp):
            watches = False

            def open(self):
                time.sleep(0.05)
                super().open()

        app = self.app()
        app.connectors.plug("slow", Slow, address="here")
        client = self.ask(app)
        calls = [in_thread(lambda: self.text(client, "slow_switch", on=True)) for _ in range(8)]
        self.assertEqual([call() for call in calls], ["It is on."] * 8)
        self.assertEqual(Lamp.history, ["slow open"])

    def test_a_server_that_stops_while_something_starts(self):
        started = threading.Event()

        class Endless(Connector):
            def open(self):
                started.set()
                self.wait(30)
                self._end.raise_if_cancelled()

        app = self.app()
        app.connectors.plug("endless", Endless)
        self.assertTrue(started.wait(5))
        before = time.monotonic()
        app.stop()
        self.assertLess(time.monotonic() - before, 2)
        self.assertNothingLoggedAbove()


if __name__ == "__main__":
    sys.exit(unittest.main())
