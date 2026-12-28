"""Stage 7: connectors that notice something: files in a folder, and the time."""

from __future__ import annotations

import json
import os
import threading
import time
import unittest
from unittest import mock

from hallway import ConfigError, ToolError
from hallway.connectors import folder
from hallway.connectors.clock import Clock, seconds_of
from hallway.connectors.folder import Folder
from hallway.device import clock
from hallway.server.cancel import CancelToken

from .support import wait_until
from .test_07_connectors import ConnectorCase


class TriggerCase(ConnectorCase):
    def setUp(self):
        super().setUp()
        self.home = os.path.join(self.tempdir(), "home")
        self.seen = []

    def plugged(self, name, connector, **settings):
        """An application that notes the events of a connector."""
        app = self.app(start=False, home=self.home)
        app.events.listen(lambda event: self.seen.append((event.name, event.data)), f"{name}.*")
        app.connectors.plug(name, connector, **settings)
        app.start()
        wait_until(lambda: app.connectors.status()[name]["state"] in ("open", "failed"))
        return app

    def next(self, count=1):
        """The next events."""
        wait_until(lambda: len(self.seen) >= count, what=f"{count} events, not {self.seen}")
        found, self.seen[:] = list(self.seen), []
        return found


class Folders(TriggerCase):
    def setUp(self):
        super().setUp()
        self.place = os.path.realpath(self.tempdir())
        settle = mock.patch.object(folder, "SETTLE_SECONDS", 0.1)
        settle.start()
        self.addCleanup(settle.stop)

    def write(self, name, text="x"):
        path = os.path.join(os.fsencode(self.place), os.fsencode(name))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as file:
            file.write(text)

    def watch(self, **settings):
        """Files are only new from the moment on when it has looked for the first time."""
        app = self.plugged("scans", Folder, path=self.place, every=0.2, **settings)
        connector = app.connectors.get("scans")
        wait_until(lambda: connector._folders, what="the first look")
        time.sleep(0.05)
        return app

    def names(self, events):
        return [(name.partition(".")[2], data["name"]) for name, data in events]

    def test_a_whole_life(self):
        self.write("old.pdf")
        app = self.watch()
        self.write("new.pdf", "four")
        path = os.path.join(self.place, "new.pdf")
        about = {"path": path, "name": "new.pdf"}
        self.assertEqual(self.next(), [("scans.added", {**about, "size": 4})])
        self.write("new.pdf", "longer")
        self.assertEqual(self.next(), [("scans.changed", {**about, "size": 6})])
        os.unlink(path)
        self.assertEqual(self.next(), [("scans.removed", about)])
        status = app.connectors.status()["scans"]
        self.assertEqual(status["facts"]["files"], 1)
        self.assertEqual(status["sends"], ["scans.added", "scans.changed", "scans.removed"])
        self.assertNothingLoggedAbove()

    def test_which_files_count(self):
        self.watch(pattern="*.pdf, *.JPG", deep=True)
        self.write("text.txt")
        self.write(".hidden.pdf")
        self.write("half.pdf.part")
        self.write(b"caf\xe9.pdf")
        self.write("inside/deeper/photo.jpg")
        self.assertEqual(self.names(self.next()), [("added", "photo.jpg")])
        os.rename(os.path.join(self.place, "half.pdf.part"), os.path.join(self.place, "half.pdf"))
        self.assertEqual(self.names(self.next()), [("added", "half.pdf")])

    def test_not_deep(self):
        self.watch(pattern=["*.pdf"])
        self.write("inside/a.pdf")
        self.write("b.pdf")
        self.assertEqual(self.names(self.next()), [("added", "b.pdf")])

    def test_nobody_gets_half_a_file(self):
        self.watch()
        with open(os.path.join(self.place, "slow.pdf"), "w") as file:
            for _ in range(8):
                file.write("x" * 10)
                file.flush()
                time.sleep(0.05)
        [(_, data)] = self.next()
        self.assertEqual(data["size"], 80)

    def test_what_came_in_the_meantime(self):
        self.write("a.pdf")
        self.write("b.pdf")
        self.watch().stop()
        self.write("c.pdf")
        os.unlink(os.path.join(self.place, "a.pdf"))
        self.assertEqual(self.seen, [])
        app = self.watch()
        self.assertEqual(self.names(self.next(2)), [("removed", "a.pdf"), ("added", "c.pdf")])
        # If other files count from now on, those are not new.
        self.write("d.txt")
        self.next()
        app.stop()
        self.watch(pattern="*.txt")
        time.sleep(0.4)
        self.assertEqual(self.seen, [])

    def test_many_at_once(self):
        with mock.patch.object(folder, "_MAX_AT_ONCE", 20):
            self.watch()
            for number in range(50):
                self.write(f"{number:02}.pdf")
            found = self.names(self.next(50))
        self.assertEqual(found, [("added", f"{number:02}.pdf") for number in range(50)])

    def test_a_folder_that_goes_away(self):
        with mock.patch("hallway.connectors.manager._PAUSE_SECONDS", 0.05):
            app = self.watch()
            self.write("a.pdf")
            self.next()
            os.rename(self.place, f"{self.place}.away")
            wait_until(app.connectors.problems, what="a complaint")
            os.rename(f"{self.place}.away", self.place)
            self.write("b.pdf")
            self.assertEqual(self.names(self.next()), [("added", "b.pdf")])
            self.assertEqual(app.connectors.problems(), {})

    def test_two_servers_of_one_home(self):
        """Only one of them reports what is new, and both hear about it."""
        app = self.watch()
        other = self.app(start=False, home=self.home)
        other.events.listen(lambda event: self.seen.append((event.name, event.data)), "scans.*")
        other.connectors.plug("scans", Folder, path=self.place, every=0.2)
        other.start()
        time.sleep(0.2)
        self.write("a.pdf")
        self.next(2)
        time.sleep(0.4)
        self.assertEqual(self.seen, [])
        self.assertEqual(len(app.events.log.recent("scans.*")), 1)

    def test_what_cannot_be_watched(self):
        app = self.app()
        for path, problem in (
            (os.path.join(self.place, "no"), "no"),
            (__file__, "this is not a folder"),
        ):
            app.connectors.plug("bad", Folder, path=path)
            with self.assertRaisesRegex(ToolError, problem):
                app.connectors.refresh("bad")
            app.connectors.unplug("bad")
        for name in ("a", "b", "c"):
            self.write(name)
        with mock.patch.object(folder, "MAX_FILES", 2):
            app.connectors.plug("bad", Folder, path=self.place)
            self.assertLogged("there are more than 2 files. Choose a smaller folder")


class Times(unittest.TestCase):
    """When it is due."""

    def setUp(self):
        zone = mock.patch.dict(os.environ, {"TZ": "Europe/Rome"})
        zone.start()
        time.tzset()
        self.addCleanup(time.tzset)
        self.addCleanup(zone.stop)

    def times(self, after, count, **settings):
        moment = time.mktime(time.strptime(after, "%Y-%m-%d %H:%M"))
        connector = Clock(**settings)
        found = []
        for _ in range(count):
            moment = connector.next(moment)
            found.append(time.strftime("%a %d %H:%M", time.localtime(moment)))
        return found

    def test_times_of_day(self):
        thursday = "2026-12-24 08:00"
        for settings, expected in (
            ({"at": "07:00"}, ["Fri 25 07:00", "Sat 26 07:00"]),
            ({"at": ["22:30", "7:00"]}, ["Thu 24 22:30", "Fri 25 07:00"]),
            ({"at": "22:30, 7:00"}, ["Thu 24 22:30", "Fri 25 07:00"]),
            ({"at": "07:00", "days": "mon-fri"}, ["Fri 25 07:00", "Mon 28 07:00"]),
            ({"at": "09:00", "days": "sat, sun"}, ["Sat 26 09:00", "Sun 27 09:00"]),
            ({"at": "09:00", "days": ["friday"]}, ["Fri 25 09:00", "Fri 01 09:00"]),
            ({"at": "09:00", "days": "Fri - Mon"}, ["Fri 25 09:00", "Sat 26 09:00"]),
            ({"at": "08:00", "days": "thu"}, ["Thu 31 08:00", "Thu 07 08:00"]),
        ):
            with self.subTest(settings):
                self.assertEqual(self.times(thursday, 2, **settings), expected)

    def test_again_and_again(self):
        for settings, expected in (
            ({"every": "7h"}, ["Thu 24 14:00", "Thu 24 21:00", "Fri 25 00:00"]),
            ({"every": "30m"}, ["Thu 24 13:30", "Thu 24 14:00", "Thu 24 14:30"]),
            ({"every": 86400}, ["Fri 25 00:00", "Sat 26 00:00", "Sun 27 00:00"]),
            (
                {"every": "12h", "days": "sat"},
                ["Sat 26 00:00", "Sat 26 12:00", "Sat 02 00:00"],
            ),
        ):
            with self.subTest(settings):
                self.assertEqual(self.times("2026-12-24 13:00", 3, **settings), expected)

    def test_nights_when_the_clock_changes(self):
        # At two o'clock it is three in spring, and in autumn at three it is two.
        self.assertEqual(
            self.times("2026-03-28 08:00", 2, at="07:00"), ["Sun 29 07:00", "Mon 30 07:00"]
        )
        self.assertEqual(
            self.times("2026-10-24 08:00", 2, at="07:00"), ["Sun 25 07:00", "Mon 26 07:00"]
        )
        # What the clock skips happens an hour later.
        self.assertEqual(
            self.times("2026-03-28 08:00", 2, at="2:30"), ["Sun 29 03:30", "Mon 30 02:30"]
        )
        self.assertEqual(
            self.times("2026-10-25 01:40", 5, every="30m"),
            ["Sun 25 02:00", "Sun 25 02:30", "Sun 25 02:00", "Sun 25 02:30", "Sun 25 03:00"],
        )

    def test_a_day_that_begins_at_one(self):
        """In some countries, such as Egypt, the clock is put forward at midnight."""
        os.environ["TZ"] = "EET-2EEST,M4.5.5/0,M10.5.4/24"
        time.tzset()
        for settings, expected in (
            ({"at": "0:00"}, ["Fri 24 01:00", "Sat 25 00:00", "Sun 26 00:00"]),
            ({"every": "45m"}, ["Thu 23 23:15", "Fri 24 01:00", "Fri 24 01:45"]),
            ({"at": "8:00", "days": "fri"}, ["Fri 24 08:00", "Fri 01 08:00", "Fri 08 08:00"]),
        ):
            with self.subTest(settings):
                self.assertEqual(self.times("2026-04-23 22:30", 3, **settings), expected)

    def test_mistakes(self):
        for settings, problem in (
            ({}, "either at or every is needed"),
            ({"at": "7:00", "every": "1h"}, "either at or every is needed"),
            ({"at": "7"}, "a time of day like 07:00, not 7"),
            ({"at": "25:00"}, "a time of day like 07:00"),
            ({"every": "soon"}, "every has to be like 30m, 2h or 1h 30m, not soon"),
            ({"every": "48h"}, "between a second and a day"),
            ({"at": "7:00", "days": "someday"}, "like mon-fri or sat,sun, not someday"),
            ({"at": "7:00", "days": "mon-wed-fri"}, "like mon-fri"),
            ({"at": "7:00", "max_late": -1}, "max_late cannot be negative"),
        ):
            with self.subTest(settings), self.assertRaisesRegex(ConfigError, problem):
                Clock(**settings)

    def test_lengths(self):
        for given, seconds in (
            ("30m", 1800),
            ("1h 30m", 5400),
            ("1h30m", 5400),
            ("90", 90),
            (45, 45),
            ("2 hours", 7200),
            ("1.5h", 5400),
            ("10 min", 600),
            ("20sec", 20),
        ):
            with self.subTest(given):
                self.assertEqual(seconds_of(given, "x"), seconds)


class Waiting(TriggerCase):
    def test_sleeping_until(self):
        for has_timer in (True, False):
            with self.subTest(has_timer), self.maybe_without_timer(has_timer):
                token = CancelToken()
                started = time.time()
                clock.sleep_until(started + 0.15, token)
                self.assertGreaterEqual(time.time() - started, 0.14)
                threading.Timer(0.1, token.cancel).start()
                started = time.time()
                clock.sleep_until(started + 30, token)
                self.assertLess(time.time() - started, 5)
                clock.sleep_until(started + 30, token)  # it is cancelled already
                clock.sleep_until(started - 30, CancelToken())  # that was long ago
                self.assertLess(time.time() - started, 5)

    def maybe_without_timer(self, has_timer):
        if has_timer:
            return mock.patch.object(clock, "LOOK_SECONDS", 60.0)
        return mock.patch.object(clock, "_sleep", return_value=False)

    @property
    def memory(self):
        return os.path.join(self.home, "data", "_connectors", "tick", "last.json")

    def last(self, **more):
        """What it remembers, or set it."""
        path = self.memory
        with open(path) as file:
            found = json.load(file)
        if more:
            with open(path, "w") as file:
                json.dump({**found, **more}, file)
        return found["last"]

    def test_it_is_due(self):
        app = self.plugged("tick", Clock, every=1)
        events = self.next(2)
        self.assertEqual({name for name, _ in events}, {"tick.due"})
        self.assertEqual(events[0][1]["late"], 0)
        status = app.connectors.status()["tick"]
        self.assertEqual(status["sends"], ["tick.due"])
        self.assertIn("next", status["facts"])
        started = time.monotonic()
        app.stop()
        self.assertLess(time.monotonic() - started, 1)

    def test_what_was_missed(self):
        now = time.time()
        twenty_minutes_ago = time.strftime("%H:%M", time.localtime(now - 1200))
        self.run_shortly(at=twenty_minutes_ago)
        self.assertEqual(self.seen, [])  # nobody knew about it at that time
        self.last(last=now - 86400)
        app = self.plugged("tick", Clock, at=twenty_minutes_ago)
        [(_, data)] = self.next()
        app.stop()
        self.assertGreater(data["late"], 1100)
        self.assertIn(twenty_minutes_ago, data["planned"])
        self.run_shortly(at=twenty_minutes_ago)
        self.assertEqual(self.seen, [])  # once is enough
        self.last(last=now - 86400)
        self.run_shortly(at=twenty_minutes_ago, max_late="10m")
        self.assertEqual(self.seen, [])  # that would be too late

    def run_shortly(self, **settings):
        """Start a server with a clock that has nothing to do right now."""
        app = self.plugged("tick", Clock, **settings)
        wait_until(lambda: os.path.exists(self.memory))
        time.sleep(0.2)
        app.stop()

    def test_the_clock_was_set_back(self):
        """What was remembered lies in the future then. It must not wait for that."""
        self.run_shortly(every=1)
        self.seen.clear()
        self.last(last=time.time() + 86400)
        self.plugged("tick", Clock, every=1)
        self.next()


if __name__ == "__main__":
    unittest.main()
