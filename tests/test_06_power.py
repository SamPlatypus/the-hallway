"""Stage 6: going easy on the phone when battery or memory run out."""

from __future__ import annotations

import os
import threading
import time
import unittest
from unittest import mock

from hallway import Hallway, tool
from hallway.device import cores, facts, governor, termux
from hallway.device.cores import economical_cores, fast_cores
from hallway.device.governor import Governor
from hallway.resources import updates
from hallway.sandbox import pool

from .support import ServerCase, in_thread, wait_until

PLUGIN = """
import os, time
from hallway import tool
NEEDS = {needs}

@tool(read_only=True, min_battery=30)
def picky() -> str:
    "Wants a full battery."
    return "done"

@tool(read_only=True)
def cores(seconds: float = 0) -> list[int]:
    "Where it runs."
    time.sleep(seconds)
    return sorted(os.sched_getaffinity(0))
"""


class PhoneCase(ServerCase):
    """Decides what the phone says about battery and memory."""

    def setUp(self):
        super().setUp()
        self.battery = {}
        self.memory = {"total": 8000 << 20, "available": 4000 << 20}
        self.asked = 0
        for patch in (
            mock.patch.object(facts, "_read_battery", self.read_battery),
            mock.patch.object(facts, "memory", self.memory.copy),
            mock.patch.object(governor, "LOOK_SECONDS", 0),
            mock.patch.object(governor, "BATTERY_SECONDS", 0),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        self.addCleanup(facts.forget)
        facts.forget()

    def read_battery(self):
        self.asked += 1
        return dict(self.battery)

    def percent(self, percent, charging=False, **more):
        self.battery = {"percent": percent, "charging": charging, **more}

    def left(self, megabytes):
        self.memory["available"] = megabytes << 20

    def app(self, *things, plugins=None, start=True, **options):
        if plugins is not None:
            home = os.path.join(os.path.realpath(self.tempdir()), "home")
            os.makedirs(os.path.join(home, "plugins"))
            for name, text in plugins.items():
                with open(os.path.join(home, "plugins", name), "w", encoding="utf-8") as file:
                    file.write(text)
            options["home"] = home
        app = Hallway("test", calls_per_minute=0, **options)
        app.tools.add(*things)
        self.addCleanup(app.server.stop, grace=0.1)
        if start:
            app.start()
        return app

    def settle(self, app, condition, what):
        """Things happen when somebody uses the server, and not before."""
        client = self.client(app.server)

        def look():
            client.list_tools()
            return condition()

        wait_until(look, what=what)
        return client


@tool(read_only=True)
def nap(seconds: float = 0.2) -> str:
    """Takes a while."""
    time.sleep(seconds)
    return "done"


class Saving(PhoneCase):
    def test_a_low_battery(self):
        self.percent(50)
        app = self.app(nap)
        heavy = app.server.limits.heavy_threads
        client = self.settle(app, lambda: self.asked >= 2, "the first look")
        self.assertEqual(app.governor.saving, "")
        self.assertEqual(app.server.pool.heavy_limit, heavy)
        self.percent(20)
        self.settle(app, lambda: app.server.pool.heavy_limit == 1, "saving")
        self.assertEqual(app.governor.saving, "the battery is at 20 %")
        self.assertLogged("saving energy: the battery is at 20 %", "info")
        started = time.monotonic()
        calls = [in_thread(client.call_tool, "nap") for _ in range(3)]
        for call in calls:
            self.assertFalse(call()["isError"])
        self.assertGreater(time.monotonic() - started, 0.55)  # one after the other
        self.percent(20, charging=True)
        self.settle(app, lambda: app.server.pool.heavy_limit == heavy, "the end of saving")
        self.assertEqual(app.governor.saving, "")
        self.assertLogged("there is enough of everything again")

    def test_it_does_not_change_all_the_time(self):
        self.percent(20)
        app = self.app()
        self.settle(app, lambda: app.governor.saving, "saving")
        for percent in (21, 22, 23):
            self.percent(percent)
            app.governor._answer()
            self.assertEqual(app.governor.saving, f"the battery is at {percent} %")
        self.percent(24)
        app.governor._answer()
        self.assertEqual(app.governor.saving, "")
        self.percent(21)
        app.governor._answer()
        self.assertEqual(app.governor.saving, "")

    def test_a_hot_phone(self):
        self.percent(90, charging=True, temperature=46.4)
        app = self.app()
        self.settle(app, lambda: app.governor.saving, "saving")
        self.assertEqual(app.governor.saving, "the phone is hot (46 °C)")

    def test_what_the_phone_does_not_tell(self):
        self.memory.clear()
        app = self.app()
        self.settle(app, lambda: self.asked >= 2, "the first look")
        self.assertEqual((app.governor.saving, app.governor.tight), ("", ""))
        self.battery = {"charging": False}
        app.governor._answer()
        self.assertEqual(app.governor.saving, "")

    def test_nobody_waits_for_the_battery(self):
        blocked = threading.Event()
        self.addCleanup(blocked.set)

        def read():
            blocked.wait(10)
            return {}

        with mock.patch.object(facts, "_read_battery", read):
            app = self.app(nap)
            client = self.client(app.server)
            started = time.monotonic()
            for _ in range(5):
                client.call_tool("nap", {"seconds": 0})
            self.assertLess(time.monotonic() - started, 2)
            self.assertTrue(app.governor._is_asking)
            blocked.set()

    def test_it_is_not_asked_all_the_time(self):
        self.percent(50)
        with (
            mock.patch.object(governor, "BATTERY_SECONDS", 300),
            mock.patch.object(governor, "LOOK_SECONDS", 1),
        ):
            app = self.app(nap)
            client = self.client(app.server)
            for _ in range(10):
                client.call_tool("nap", {"seconds": 0})
        wait_until(lambda: self.asked)
        self.assertEqual(self.asked, 1)

    def test_nothing_happens_without_work(self):
        self.app()
        time.sleep(0.1)
        self.assertEqual(self.asked, 0)

    def test_a_sleeping_phone_does_not_keep_the_time(self):
        """What was read before the phone slept for an hour is old."""
        self.percent(50)
        with mock.patch.object(facts, "clock", return_value=1000.0) as now:
            facts.battery()
            facts.battery()
            self.assertEqual(self.asked, 1)
            self.assertEqual(facts.known_battery(), (self.battery, 0))
            now.return_value += 3600
            self.assertEqual(facts.known_battery(), (self.battery, 3600))
            facts.battery()
            self.assertEqual(self.asked, 2)
        self.assertAlmostEqual(facts.clock(), facts.clock(), delta=1)

    def test_an_event(self):
        events = []
        self.percent(10)
        self.left(100)
        app = self.app(start=False)
        app.server.observe(lambda event, data: events.append(data) if event == "power" else None)
        app.start()
        self.settle(app, lambda: events and events[-1]["saving"], "the event")
        self.assertEqual(events[-1]["saving"], "the battery is at 10 %")
        self.assertEqual(events[-1]["tight"], "only 100 MB of memory are available")
        self.assertLogged("saving energy and memory")
        status = app.governor.status()
        self.assertEqual(status["battery"], self.battery)
        self.assertEqual(status["saving"], "the battery is at 10 %")

    def test_two_threads_look_at_once(self):
        """The slower one must not have the last word with old news."""
        events = []
        self.left(100)
        app = self.app(start=False)

        def listener(event, data):
            if event == "power":
                if not events and not self.battery:
                    self.percent(10)
                    facts.battery(0)
                    in_thread(app.governor.look)()
                events.append((bool(data["saving"]), bool(data["tight"])))

        app.server.observe(listener)
        app.start()
        app.governor.look()
        wait_until(lambda: len(events) == 2, what="both events")
        self.assertEqual(events, [(False, True), (True, True)])

    def test_the_latest_answer_counts(self):
        """The phone may answer while another thread is still looking at something else."""
        app = self.app()

        def memory():
            self.percent(10)
            facts.battery(0)
            return dict(self.memory)

        with mock.patch.object(facts, "memory", memory):
            app.governor.look()
        self.assertEqual(app.governor.saving, "the battery is at 10 %")

    def test_shared_storage_is_looked_at_less_often(self):
        folder = self.tempdir()
        app = self.app(start=False)
        app.share.folder(folder, "notes")
        delays = []
        with mock.patch.object(updates, "is_shared", return_value=True):
            app.start()
            reactor = app.server.reactor
            later = reactor.later
            reactor.later = lambda seconds, call: delays.append(seconds) or later(seconds, call)
            client = self.client(app.server)
            with client.listen(resources=[f"file://{folder}"]):
                wait_until(lambda: 30.0 in delays, what="the usual pause")
                self.assertNotIn(300.0, delays)
                self.percent(5)
                self.settle(app, lambda: app.governor.saving, "saving")
                reactor.call(app.resources._updates._look)
                wait_until(lambda: 300.0 in delays, what="a longer pause")

    def test_without_a_governor(self):
        self.percent(5)
        app = self.app(governor=False)
        self.assertIsNone(app.governor)
        self.client(app.server).list_tools()
        self.assertEqual(self.asked, 0)

    def test_other_limits(self):
        self.percent(40)
        app = self.app(governor=Governor(saving_below=50))
        self.assertIs(app.governor.sandbox, app.sandbox)
        self.settle(app, lambda: app.governor.saving, "saving")


class Picky(PhoneCase):
    def test_a_tool_that_needs_energy(self):
        @tool(min_battery=30)
        def index() -> str:
            """Reads everything."""
            return "done"

        app = self.app(index, plugins={"demo.py": PLUGIN.format(needs={})})
        client = self.client(app.server)
        self.assertNotIn("min_battery", str(client.list_tools()))
        for name in ("index", "picky"):
            for percent, charging, works in (
                (29, False, False),
                (29, True, True),
                (30, False, True),
            ):
                with self.subTest(f"{name} at {percent}, charging: {charging}"):
                    self.percent(percent, charging)
                    facts.forget()
                    result = client.call_tool(name)
                    self.assertEqual(result["isError"], not works)
                    if not works:
                        self.assertEqual(
                            result["content"][0]["text"],
                            f"The battery is at 29 %, and {name} needs at least 30 %. "
                            "Charge the phone first.",
                        )
            self.battery = {}
            facts.forget()
            self.assertFalse(client.call_tool(name)["isError"])  # nobody knows


class Memory(PhoneCase):
    def processes(self, app):
        return [status["plugin"] for status in app.sandbox.status()]

    def test_little_memory(self):
        plugins = {
            f"p{n}.py": PLUGIN.format(needs={}).replace("cores", f"c{n}").replace("picky", f"k{n}")
            for n in range(3)
        }
        app = self.app(plugins=plugins)
        client = self.client(app.server)
        for number in range(3):
            client.call_tool(f"c{number}")
        self.assertEqual(len(self.processes(app)), 3)
        self.left(500)
        self.settle(app, lambda: not self.processes(app), "the end of the idle processes")
        self.assertEqual(app.governor.tight, "only 500 MB of memory are available")
        self.assertEqual(app.server.pool.heavy_limit, 1)
        for number in range(3):
            self.assertFalse(client.call_tool(f"c{number}")["isError"])
            self.assertEqual(self.processes(app), [f"p{number}.py"])  # one at a time
        with mock.patch.object(pool, "_FRUGAL_SECONDS", 0.1):
            client.call_tool("c0")
            app.sandbox.set_frugal(True)
            wait_until(lambda: not self.processes(app), what="the end of the last one")
        self.left(700)  # not enough to be on the good side
        app.governor._answer()
        self.assertTrue(app.governor.tight)
        self.left(900)
        app.governor._answer()
        self.assertFalse(app.governor.tight)
        for number in range(3):
            client.call_tool(f"c{number}")
        self.assertEqual(len(self.processes(app)), 3)

    def test_a_plugin_that_needs_too_much(self):
        app = self.app(plugins={"demo.py": PLUGIN.format(needs={"memory_mb": 2000})})
        client = self.client(app.server)
        self.left(1000)
        self.assertFalse(client.call_tool("cores")["isError"])
        app.sandbox.trim()
        self.left(999)
        result = client.call_tool("cores")
        self.assertTrue(result["isError"])
        self.assertEqual(
            result["content"][0]["text"],
            "cores is not possible right now: it may need 2000 MB of memory, and only 999 MB are "
            "left on the phone",
        )

    def test_nearly_nothing_left(self):
        app = self.app(plugins={"demo.py": PLUGIN.format(needs={})})
        client = self.client(app.server)
        app.sandbox.trim()
        self.left(20)
        result = client.call_tool("cores")
        self.assertIn("it needs memory, and only 20 MB are left", result["content"][0]["text"])
        self.memory.clear()  # nobody knows
        self.assertFalse(client.call_tool("cores")["isError"])


class Cores(PhoneCase):
    def speeds(self, *speeds, name="cpufreq/cpuinfo_max_freq"):
        """Pretend that the processor has these cores."""
        folder = self.tempdir()
        for number, speed in enumerate(speeds):
            path = os.path.join(folder, f"cpu{number}", name)
            os.makedirs(os.path.dirname(path))
            with open(path, "w", encoding="ascii") as file:
                file.write(f"{speed}\n")
        patches = (
            mock.patch.object(cores, "_CORES", folder),
            mock.patch.object(os, "sched_getaffinity", return_value=set(range(len(speeds)))),
        )
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def test_the_slow_ones(self):
        self.speeds(1800000, 1800000, 1800000, 1800000, 2400000, 2400000, 2400000, 3000000)
        self.assertEqual(economical_cores(), (0, 1, 2, 3))

    def test_the_fast_ones(self):
        self.speeds(1800000, 1800000, 1800000, 1800000, 2400000, 2400000, 2400000, 3000000)
        self.assertEqual(fast_cores(), (4, 5, 6, 7))

    def test_by_what_they_achieve(self):
        """The clock of a slow core can be almost as fast as that of a fast one."""
        self.speeds(*[332] * 6, 1024, 1024, name="cpu_capacity")
        self.assertEqual(economical_cores(), (0, 1, 2, 3, 4, 5))
        self.assertEqual(fast_cores(), (6, 7))

    def test_if_all_are_alike(self):
        self.speeds(2000000, 2000000)
        self.assertEqual(economical_cores(), ())
        self.assertEqual(fast_cores(), (0, 1))

    def test_if_nobody_knows(self):
        with mock.patch.object(cores, "_CORES", "/does/not/exist"):
            self.assertEqual(economical_cores(), ())
            self.assertEqual(fast_cores(), ())

    @unittest.skipUnless(len(os.sched_getaffinity(0)) > 1, "needs two cores")
    def test_plugins_run_there(self):
        everywhere = sorted(os.sched_getaffinity(0))
        app = self.app(plugins={"demo.py": PLUGIN.format(needs={})})
        client = self.client(app.server)
        self.assertEqual(client.call_tool("cores")["structuredContent"], everywhere)
        app.sandbox.trim()
        self.percent(10)
        with mock.patch.object(governor, "economical_cores", return_value=(everywhere[0],)):
            self.settle(app, lambda: app.governor.saving, "saving")
        self.assertEqual(client.call_tool("cores")["structuredContent"], everywhere[:1])
        self.assertEqual(sorted(os.sched_getaffinity(0)), everywhere)  # not the server itself
        app.sandbox.trim()
        app.sandbox.cores = (4095,)  # not one of those that this app may use
        self.assertEqual(client.call_tool("cores")["structuredContent"], everywhere)


class Sources(ServerCase):
    """Where the facts about the battery come from."""

    def setUp(self):
        super().setUp()
        self.folder = self.tempdir()
        patch = mock.patch.object(facts, "_POWER_SUPPLY", self.folder)
        patch.start()
        self.addCleanup(patch.stop)
        self.addCleanup(facts.forget)
        facts.forget()

    def test_the_kernel_is_asked_first(self):
        os.makedirs(os.path.join(self.folder, "battery"))
        answers = {"capacity": 40, "status": "Not charging", "temp": 312, "health": "Good"}
        for name, value in answers.items():
            path = os.path.join(self.folder, "battery", name)
            with open(path, "w", encoding="ascii") as file:
                file.write(f"{value}\n")
        with mock.patch.object(termux, "is_available") as available:
            self.assertEqual(
                facts.battery(),
                {
                    "percent": 40,
                    "charging": False,
                    "status": "not charging",
                    "plugged": True,
                    "temperature": 31.2,
                    "health": "good",
                },
            )
        available.assert_not_called()

    def test_then_termux(self):
        answer = {"percentage": 7, "status": "DISCHARGING"}
        with (
            mock.patch.object(termux, "is_available", return_value=True),
            mock.patch.object(termux, "ask", return_value=answer),
        ):
            self.assertEqual(facts.battery()["percent"], 7)

    def test_nobody(self):
        with mock.patch.object(termux, "is_available", return_value=False):
            self.assertEqual(facts.battery(), {})
            self.assertEqual(facts.known_battery()[0], {})


del PhoneCase


if __name__ == "__main__":
    unittest.main()
