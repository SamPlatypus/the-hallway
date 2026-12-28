"""Stage 6: the manifest ``config.json`` and the commands that change it."""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import stat
import threading
import unittest
from unittest import mock

from hallway import Hallway, log, manifest, tool
from hallway.config import (
    SETTINGS,
    Config,
    _loaded,
    describe,
    fill_in,
    keys,
    load_variables,
    read_variables,
    write_variables,
)
from hallway.errors import ConfigError, RpcError
from hallway.home import Home
from hallway.protocol import jsonrpc
from hallway.protocol.uri import from_path
from hallway.registry.schema import Schema
from hallway.server import inner

from .support import ServerCase, age, in_thread
from .test_03_cli import CommandCase


class HomeCase(ServerCase):
    """Has a home and folders to share."""

    def setUp(self):
        super().setUp()
        self.base = os.path.realpath(self.tempdir())
        self.home = Home(os.path.join(self.base, "home"))
        self.home.create()
        patch = mock.patch.dict(os.environ)
        patch.start()
        self.addCleanup(patch.stop)
        self.addCleanup(_loaded.clear)

    def folder(self, name, **files):
        path = os.path.join(self.base, name)
        os.makedirs(path)
        for file_name, text in files.items():
            with open(os.path.join(path, f"{file_name}.txt"), "w", encoding="utf-8") as file:
                file.write(text)
        return path

    def configure(self, text=None, **values):
        """Write the file, the way an editor does."""
        text = json.dumps(values) if text is None else text
        with open(self.home.config, "w", encoding="utf-8") as file:
            file.write(text)
        # A phone may take less than a tick of its clock from one version to the next.
        self._tick = getattr(self, "_tick", os.stat(self.home.config).st_mtime_ns) + 1000
        os.utime(self.home.config, ns=(self._tick, self._tick))

    def app(self, *, start=True, **options):
        app = Hallway.from_home(self.home.path, calls_per_minute=0, **options)
        self.addCleanup(app.server.stop, grace=0.1)
        if start:
            app.start()
        return app

    def ask(self, app, **options):
        return self.client(app.server, **options)

    def names(self, client):
        return [tool["name"] for tool in client.list_tools()]

    def text(self, client, tool, **arguments):
        return client.call_tool(tool, arguments)["content"][0]["text"]


class File(HomeCase):
    def read(self, text):
        self.configure(text)
        return Config.read(self.home.config)

    def assertMistake(self, text, *fragments):
        with self.assertRaises(ConfigError) as caught:
            self.read(text)
        for fragment in ("config.json: ", *fragments):
            self.assertIn(fragment, str(caught.exception))

    def test_nothing_is_needed(self):
        config = Config.read(self.home.config)
        self.assertEqual(config["name"], "hallway")
        self.assertEqual(config["limits.timeout"], 30)
        self.assertEqual(config["limits"]["memory_mb"], 256)
        self.assertEqual(config["folders"], [])
        self.assertIsNone(config["instructions"])
        self.assertEqual(config.shares(), [])
        self.assertIs(self.read("{}")["builtin"], True)

    def test_every_setting_is_described(self):
        Schema(SETTINGS)
        for key in keys():
            schema = describe(key)
            self.assertTrue(schema["description"], key)
            if "default" in schema:
                self.assertEqual(Schema(schema).problems(schema["default"]), [], key)

    def test_a_group_is_completed(self):
        config = self.read('{"limits": {"timeout": 60}}')
        self.assertEqual(config["limits.timeout"], 60)
        self.assertEqual(config["limits"]["processes"], 3)
        self.assertTrue(config.is_set("limits.timeout"))
        self.assertFalse(config.is_set("limits.processes"))

    def test_short_forms(self):
        config = self.read(
            '{"folders": ["documents:", {"path": "~/n", "write": true}], '
            '"databases": "~/a.db", "apis": {"sync": "http://localhost:1"}, "phone": true}'
        )
        self.assertEqual(
            config.shares(),
            [
                ("folder", {"path": "documents:"}),
                ("folder", {"path": "~/n", "write": True}),
                ("database", {"path": "~/a.db"}),
                ("api", {"name": "sync", "url": "http://localhost:1"}),
                ("phone", {"private": []}),
            ],
        )
        self.assertEqual(config.values["folders"][0], "documents:")  # not written in full

    def test_mistakes_in_the_json(self):
        self.assertMistake('{"folders": [\n  "a"\n  "b"]}', "line 3", "delimiter")
        self.assertMistake("{“name”: 1}", 'line 1: use " and not “')
        self.assertMistake("[]", "expected object")
        self.assertMistake("", "line 1")

    def test_mistakes_in_the_values(self):
        self.assertMistake('{"name": 5}', "name: expected string")
        self.assertMistake('{"limits": {"timeout": 0}}', "limits.timeout: must be at least 1")
        self.assertMistake('{"folders": [{"write": true}]}', "folders[0]", "path")
        self.assertMistake('{"background": {"log": "loud"}}', "background.log", '"debug"')
        self.assertMistake('{"apis": {"a": {"headers": {"X": 1}}}}', "apis.a")

    def test_unknown_names_are_only_noted(self):
        config = self.read(
            '{"colour": 1, "limits": {"speed": 2}, "folders": [{"path": "a", "writ": 1}]}'
        )
        self.assertEqual(config.unknown, ["colour", "limits.speed", "folders[0].writ"])

    def test_setting(self):
        config = Config()
        for key, text, value in (
            ("limits.timeout", "60", 60),
            ("builtin", "off", False),
            ("builtin", "Yes", True),
            ("background.http", "9000", 9000),
            ("background.http", "off", False),
            ("model", "on", True),
            ("model", "http://localhost:1", "http://localhost:1"),
            ("phone", "clipboard, location", ["clipboard", "location"]),
            ("plugins", "~/a", ["~/a"]),
            ("plugins", '["~/a", "~/b"]', ["~/a", "~/b"]),
            ("instructions", "off", "off"),
        ):
            with self.subTest(f"{key}={text}"):
                config.set(key, text)
                self.assertEqual(config[key], value)
                self.assertIs(type(config[key]), type(value))

    def test_a_wrong_value_changes_nothing(self):
        config = Config({"limits": {"timeout": 5}})
        with self.assertRaisesRegex(ConfigError, "limits.timeout: expected integer"):
            config.set("limits.timeout", "soon")
        self.assertEqual(config["limits.timeout"], 5)
        with self.assertRaisesRegex(ConfigError, "background.http: must be at least 1024"):
            config.set("background.http", "80")
        with self.assertRaisesRegex(ConfigError, "Did you mean limits.timeout"):
            config.set("limits.timeot", "5")
        with self.assertRaisesRegex(ConfigError, "there is no setting nonsense$"):
            config["nonsense"]

    def test_resetting(self):
        config = Config({"limits": {"timeout": 5}, "name": "a"})
        config.reset("limits.timeout")
        self.assertEqual(config.values, {"name": "a"})
        config.reset("limits.timeout")
        with self.assertRaises(ConfigError):
            config.reset("limits.timeot")

    def test_writing(self):
        config = Config.read(self.home.config)
        config.set("name", "Bücher")
        config.write()
        self.assertEqual(stat.S_IMODE(os.stat(self.home.config).st_mode), 0o600)
        with open(self.home.config, encoding="utf-8") as file:
            self.assertEqual(file.read(), '{\n  "name": "Bücher"\n}\n')
        self.assertEqual(
            sorted(os.listdir(self.home.path)), ["config.json", "data", "plugins", "prompts"]
        )

    def test_writing_can_fail(self):
        config = Config({}, os.path.join(self.base, "missing", "config.json"))
        with self.assertRaisesRegex(ConfigError, "cannot be written: No such file"):
            config.write()

    def test_adding_and_removing(self):
        config = Config()
        config.add("folder", {"path": "~/notes", "name": "", "write": False})
        config.add("folder", {"path": "~/work", "name": "job", "write": True})
        config.add("database", {"path": "~/money.db", "name": ""})
        config.add("api", {"name": "sync", "url": "http://localhost:1"})
        config.add("phone", {"private": []})
        self.assertEqual(
            config.values,
            {
                "folders": ["~/notes", {"path": "~/work", "name": "job", "write": True}],
                "databases": ["~/money.db"],
                "apis": {"sync": {"url": "http://localhost:1"}},
                "phone": True,
            },
        )
        config.add("folder", {"path": "~/notes", "write": True})  # the same with more rights
        self.assertEqual(config.values["folders"][1], {"path": "~/notes", "write": True})
        config.add("phone", {"private": ["location"]})
        config.add("phone", {"private": ["clipboard"]})
        self.assertEqual(config["phone"], ["clipboard", "location"])
        home = os.path.expanduser("~")
        for name in ("Notes", "job", "money", "SYNC", "phone"):
            self.assertTrue(config.remove(name), name)
        self.assertEqual(config.values, {})
        self.assertFalse(config.remove("notes"))
        config.add("folder", {"path": "~/notes"})
        self.assertTrue(config.remove(f"{home}/notes"))


class Secrets(HomeCase):
    def test_they_last(self):
        for read in (self.home.read_token, self.home.read_secret):
            self.assertEqual(read(), read())
            self.assertEqual(len(read()), 32)
        self.assertNotEqual(self.home.read_secret().decode(), self.home.read_token())
        for path in (self.home.token, self.home.secret):
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)

    def test_several_at_once(self):
        readers = [in_thread(self.home.read_token) for _ in range(8)]
        self.assertEqual(len({read() for read in readers}), 1)

    def test_another_process_is_writing(self):
        with open(self.home.token, "w", encoding="ascii"):
            pass
        reader = in_thread(self.home.read_token)
        with open(self.home.token, "w", encoding="ascii") as file:
            file.write("abc\n")
        self.assertEqual(reader(), "abc")
        with open(self.home.token, "w", encoding="ascii"):
            pass
        with mock.patch("time.sleep"), self.assertRaisesRegex(ConfigError, "is empty"):
            self.home.read_token()

    def test_a_full_disk(self):
        """The server has to do without a lasting secret, but the password must be known."""
        real = open

        def full(path, *arguments, **options):
            if isinstance(path, int):
                os.close(path)
                raise OSError(28, "No space left on device")
            return real(path, *arguments, **options)

        with mock.patch("builtins.open", full):
            self.assertEqual(len(self.home.read_secret()), 32)
            with self.assertRaises(OSError):
                self.home.read_token()
        self.assertFalse(os.path.exists(self.home.secret))


class Variables(HomeCase):
    def write(self, text):
        with open(self.home.variables, "w", encoding="utf-8") as file:
            file.write(text)

    def test_reading(self):
        self.write("# mine\nA=1\nexport B = two words \nC='x=y'\n\nD=\nnonsense\n1E=2\n")
        self.assertEqual(
            read_variables(self.home.variables), {"A": "1", "B": "two words", "C": "x=y", "D": ""}
        )
        self.assertEqual(read_variables(os.path.join(self.base, "missing")), {})

    def test_only_the_owner_may_read_them(self):
        write_variables(self.home.variables, {"A": "1"})
        self.assertEqual(stat.S_IMODE(os.stat(self.home.variables).st_mode), 0o600)
        self.assertEqual(read_variables(self.home.variables), {"A": "1"})

    def test_the_shell_counts_more(self):
        os.environ["HALLWAY_T1"] = "shell"
        os.environ.pop("HALLWAY_T2", None)
        self.write("HALLWAY_T1=file\nHALLWAY_T2=file")
        load_variables(self.home.variables)
        self.assertEqual((os.environ["HALLWAY_T1"], os.environ["HALLWAY_T2"]), ("shell", "file"))
        self.write("HALLWAY_T1=new\nHALLWAY_T2=new")
        load_variables(self.home.variables)
        self.assertEqual((os.environ["HALLWAY_T1"], os.environ["HALLWAY_T2"]), ("shell", "new"))

    def test_filling_in(self):
        os.environ["HALLWAY_T1"] = "abc"
        self.assertEqual(fill_in("Bearer $HALLWAY_T1, ${HALLWAY_T1}d 5$"), "Bearer abc, abcd 5$")
        with self.assertRaisesRegex(ConfigError, "hallway secret HALLWAY_T9"):
            fill_in("$HALLWAY_T9")


class Following(HomeCase):
    def test_what_the_file_says(self):
        notes = self.folder("notes", today="Buy milk")
        self.configure(
            name="pocket",
            instructions="Be kind.",
            folders=[{"path": notes, "description": "What I have to do", "write": True}],
            phone=True,
            limits={"timeout": 12, "processes": 2, "memory_mb": 99, "max_text": 1000},
        )
        app = self.app()
        self.assertEqual(app.manifest.problems, {})
        self.assertEqual(app.server.name, "pocket")
        limits = app.sandbox.limits
        self.assertEqual((limits.call_seconds, limits.max_processes, limits.memory_mb), (12, 2, 99))
        self.assertEqual(app.tools.max_text, 1000)
        client = self.ask(app)
        self.assertEqual(client.instructions, "Be kind.")
        self.assertIn("write_file", self.names(client))
        self.assertIn("phone_status", self.names(client))
        self.assertEqual(self.text(client, "read_file", path="today.txt"), "Buy milk")

    def test_a_change_while_it_runs(self):
        one, two = self.folder("one", a="first"), self.folder("two", b="second")
        self.configure(folders=[{"path": one, "write": True}])
        app = self.app()
        client = self.ask(app)
        self.assertIn("write_file", self.names(client))
        self.configure(folders=[two], builtin=False)
        self.assertEqual(self.names(client), ["list_files", "read_file", "search_files"])
        self.assertEqual(self.text(client, "read_file", path="two/b.txt"), "second")
        self.assertIn("There is no", self.text(client, "read_file", path="one/a.txt"))
        self.assertEqual([f.name for f in app.share.folders], ["two"])
        self.configure()
        self.assertEqual(self.names(client), ["calculate", "now"])
        self.assertEqual(client.list_resources(), [])

    def test_what_was_taken_back_is_gone_for_everybody(self):
        one, two = self.folder("one", a="first"), self.folder("two", b="second")
        age(one)
        age(two)
        self.configure(folders=[one, two])
        app = self.app()
        client = self.ask(app)
        gone, stays = (from_path(f"{path}.txt") for path in (f"{two}/b", f"{one}/a"))
        self.assertEqual(client.read_resource(gone)[0]["text"], "second")
        with client.listen(resources=True, uris=[gone, stays]) as events:
            self.configure(folders=[one])
            self.assertEqual(events.get(timeout=5)[0], "notifications/resources/list_changed")
            with self.assertRaises(RpcError) as caught:
                client.read_resource(gone)
            self.assertEqual(caught.exception.code, jsonrpc.INVALID_PARAMS)
            for path in (f"{two}/b.txt", f"{one}/a.txt"):
                with open(path, "a", encoding="utf-8") as file:
                    file.write(" changed")
            heard = []
            while not heard or heard[-1][0] != "notifications/resources/updated":
                heard.append(events.get(timeout=5))
            self.assertEqual(heard[-1][1]["uri"], stays)
        self.assertEqual(client.read_resource(stays)[0]["text"], "first changed")

    def test_a_change_during_a_call(self):
        self.configure(folders=[self.folder("notes")])
        started, release = threading.Event(), threading.Event()

        def wait(ctx) -> int:
            "Waits."
            started.set()
            release.wait(5)
            return len(ctx.call("list_files"))

        app = self.app(start=False)
        app.tools.add(tool(wait, name="wait", read_only=True))
        app.start()
        client = self.ask(app)
        call = in_thread(client.call_tool, "wait")
        started.wait(5)
        self.configure()
        self.assertNotIn("list_files", self.names(client))
        release.set()
        self.assertIn("Unknown tool: list_files", call()["content"][0]["text"])
        self.assertTrue(client.call_tool("wait")["isError"])

    def test_what_stays_is_left_alone(self):
        one, two = self.folder("one", a="first"), self.folder("two")
        self.configure(folders=[one, two])
        app = self.app()
        kept = app.share.folders[0]
        self.configure(folders=[one])
        client = self.ask(app)
        self.assertEqual(self.text(client, "read_file", path="a.txt"), "first")
        self.assertIs(app.share.folders[0], kept)

    def test_everything_can_be_taken_back(self):
        path = os.path.join(self.base, "a.db")
        with sqlite3.connect(path) as database:
            database.execute("CREATE TABLE t (x)")
        database.close()
        self.configure(
            databases=[{"path": path, "name": "money"}],
            apis={"sync": {"url": "http://127.0.0.1:1", "endpoints": {"a": "All of it"}}},
            phone=["clipboard"],
        )
        app = self.app()
        client = self.ask(app)
        self.assertIn("query_database", self.names(client))
        uris = {r["uri"] for r in client.list_resources()}
        self.assertTrue({"api://sync/a", "device://battery"} <= uris, uris)
        self.configure()
        self.assertEqual(self.names(client), ["calculate", "now"])
        self.assertEqual(client.list_resources(), [])
        self.assertEqual(client.list_resource_templates(), [])
        self.assertEqual(app.manifest.shared(), [])

    def test_a_mistake_changes_nothing(self):
        notes = self.folder("notes")
        self.configure(folders=[notes])
        app = self.app()
        client = self.ask(app)
        for text in ('{"folders": [', '{"folders": 5}'):
            self.configure(text)
            self.assertIn("list_files", self.names(client))
            (path,) = app.registry.status()["errors"]
            self.assertEqual(path, self.home.config)
        self.assertLogged("config.json: line 1: Expecting value", "warning")
        self.assertLogged("config.json: folders: expected array", "warning")
        self.configure()
        self.assertEqual(self.names(client), ["calculate", "now"])
        self.assertEqual(app.registry.status()["errors"], {})

    def test_a_mistake_at_the_start(self):
        self.configure('{"folders": 5}')
        with self.assertRaisesRegex(ConfigError, "config.json: folders: expected array"):
            self.app()

    def test_what_is_missing_is_tried_again(self):
        path = os.path.join(self.base, "card")
        self.configure(folders=[path])
        app = self.app()
        self.assertEqual(list(app.manifest.problems), [path])
        self.assertLogged("cannot be shared. It does not exist", "warning")
        client = self.ask(app)
        self.assertEqual(self.names(client), ["calculate", "now"])
        self.log.clear()
        self.folder("card", a="found")
        self.assertEqual(self.names(client), ["calculate", "now"])  # not all the time
        app.manifest.forget()
        self.assertEqual(self.text(client, "read_file", path="a.txt"), "found")
        self.assertEqual(app.manifest.problems, {})
        self.assertNothingLoggedAbove("warning")

    def test_clients_hear_about_it(self):
        self.configure()
        app = self.app()
        client = self.ask(app)
        with client.listen(tools=True) as events:
            self.configure(folders=[self.folder("notes")])
            self.assertEqual(events.get(timeout=5)[0], "notifications/tools/list_changed")
        self.assertIn("list_files", self.names(client))

    def test_a_model(self):
        self.configure(model="http://127.0.0.1:9", model_key="$HALLWAY_T5")
        app = self.app()
        self.assertIn("hallway secret HALLWAY_T5", app.manifest.problems["model"])
        self.assertNotIn(inner.MODEL, app.server.offers)
        write_variables(self.home.variables, {"HALLWAY_T5": "sesame"})
        self.names(self.ask(app))
        self.assertEqual(app.manifest.problems, {})
        model = app.server.offers[inner.MODEL].__self__
        self.assertEqual(model.headers["Authorization"], "Bearer sesame")
        self.configure(model="ftp://localhost")
        self.names(self.ask(app))
        self.assertIn("model", app.manifest.problems)
        self.configure()
        self.names(self.ask(app))
        self.assertNotIn(inner.MODEL, app.server.offers)

    def test_a_password_of_a_service(self):
        self.configure(
            apis={"lamp": {"url": "http://127.0.0.1:9", "headers": {"Key": "$HALLWAY_T6"}}}
        )
        app = self.app()
        self.assertIn("HALLWAY_T6", app.manifest.problems["lamp"])
        write_variables(self.home.variables, {"HALLWAY_T6": "sesame"})
        self.names(self.ask(app))
        self.assertEqual(app.share.apis[0].headers, {"Key": "sesame"})

    def test_what_needs_a_restart(self):
        self.configure(name="a")
        app = self.app()
        self.configure(name="b", limits={"timeout": 5})
        self.names(self.ask(app))
        self.assertEqual(app.manifest.outdated, ["name", "limits.timeout"])
        self.assertLogged("changes of name, limits.timeout need a restart")
        told = []
        app.manifest.on_outdated = lambda: told.append(list(app.manifest.outdated))
        self.configure(name="c")
        self.names(self.ask(app))
        self.configure(name="a")
        self.names(self.ask(app))
        self.assertEqual(told, [["name"]])

    def test_the_program_counts_more(self):
        self.configure(name="file", builtin=True, model=True, instructions="file")
        app = self.app(name="mine", builtin=False, model=None, instructions="mine")
        client = self.ask(app)
        self.assertEqual(app.server.name, "mine")
        self.assertEqual(client.instructions, "mine")
        self.assertEqual(self.names(client), [])
        self.assertNotIn(inner.MODEL, app.server.offers)

    def test_adjusting(self):
        notes, more = self.folder("notes"), self.folder("more")
        self.configure()
        app = self.app(adjust=lambda config: config.add("folder", {"path": notes}))
        client = self.ask(app)
        self.assertEqual([f.name for f in app.share.folders], ["notes"])
        self.configure(folders=[more])
        self.names(client)
        self.assertEqual({f.name for f in app.share.folders}, {"notes", "more"})

    def test_looking_costs_next_to_nothing(self):
        self.configure(folders=[self.folder("notes")])
        app = self.app()
        with (
            mock.patch.object(manifest.Config, "read") as read,
            mock.patch.object(app.manifest, "apply") as apply,
        ):
            for _ in range(5):
                self.names(self.ask(app))
        read.assert_not_called()
        apply.assert_not_called()

    def test_an_app_without_a_file(self):
        self.configure(folders=[self.folder("notes")])
        app = Hallway(home=self.home.path)
        self.assertIsNone(app.manifest)
        self.assertEqual(app.share.folders, [])


class Commands(CommandCase):
    def config(self):
        with open(os.path.join(self.home, "config.json"), encoding="utf-8") as file:
            return json.load(file)

    def notes(self, name="notes"):
        path = os.path.join(os.path.dirname(self.home), name)
        os.makedirs(path)
        return path

    def test_sharing(self):
        self.assertIn("Nothing is shared yet", self.succeed("share"))
        notes, work = self.notes(), self.notes("work")
        self.assertEqual(self.succeed("share", notes), f"Shared: notes  {notes}\n")
        output = self.succeed("share", "--write", f"job={work}", "--phone", "clipboard,location")
        self.assertIn(f"job  {work}  (may be changed)", output)
        output = self.succeed("share")
        self.assertIn(f"notes  {notes}\njob  {work}  (may be changed)\n", output)
        self.assertIn("phone  battery, memory, storage, clipboard, location", output)
        self.assertIn("write_file", self.succeed("tools"))
        self.assertIn("job/", self.succeed("call", "list_files"))
        self.assertIn("Not shared any more: job", self.succeed("unshare", "job", "phone"))
        self.assertEqual(self.config(), {"folders": [notes]})
        self.fail_with("nothing with the name job is shared. Shared are: notes", "unshare", "job")

    def test_a_name_goes_to_another_folder(self):
        notes, other = self.notes(), self.notes("other")
        self.succeed("share", f"job={notes}")
        output = self.succeed("share", "--write", f"Job={other}")
        self.assertEqual(
            output, f"Shared: Job  {other}  (may be changed)\nNot shared any more: {notes}\n"
        )
        expected = {"folders": [{"path": other, "name": "Job", "write": True}]}
        self.assertEqual(self.config(), expected)
        # The same folder with other options is still the same folder.
        self.assertEqual(self.succeed("share", f"job={other}"), f"Shared: job  {other}\n")
        self.succeed("share", "x=http://localhost:1/a")
        output = self.succeed("share", "x=http://localhost:2/b")
        self.assertIn("Not shared any more: http://localhost:1/a", output)

    def test_two_with_the_same_name(self):
        notes, other = self.notes(), self.notes("other/Notes")
        self.succeed("share", notes)
        text = f"{notes} has the same name. Choose another one: hallway share NAME={other}"
        self.fail_with(text, "share", other)
        self.assertEqual(self.config(), {"folders": [notes]})
        for name in (notes, other):
            with contextlib.closing(sqlite3.connect(f"{name}/money.db")) as database:
                database.execute("CREATE TABLE spent (day, amount)")
        self.succeed("share", f"{notes}/money.db")
        self.fail_with(f"{notes}/money.db has the same name", "share", f"{other}/money.db")
        output = self.succeed("share", f"money={other}/money.db")
        self.assertIn(f"Not shared any more: {notes}/money.db", output)

    def test_a_folder_that_is_missing_is_created(self):
        path = os.path.join(os.path.dirname(self.home), "Notizen")
        output = self.succeed("share", "--write", f"notes={path}")
        self.assertEqual(output, f"Shared: notes  {path}  (a new folder, may be changed)\n")
        self.assertTrue(os.path.isdir(path))
        self.assertNotIn("new", self.succeed("share", "--write", f"notes={path}"))

    def test_a_database_is_recognized(self):
        path = os.path.join(self.notes(), "money.db")
        with sqlite3.connect(path) as database:
            database.execute("CREATE TABLE spent (day, amount)")
        database.close()
        self.assertIn(f"budget  {path}  (database)", self.succeed("share", f"budget={path}"))
        self.assertEqual(self.config(), {"databases": [{"path": path, "name": "budget"}]})
        self.assertIn("spent", self.succeed("read", "db://budget"))

    def test_a_service(self):
        output = self.succeed("share", "--api", "sync=http://localhost:8384/rest")
        self.assertIn("sync  http://localhost:8384/rest  (web service)", output)
        self.assertEqual(self.config(), {"apis": {"sync": {"url": "http://localhost:8384/rest"}}})

    def test_the_kind_is_recognized(self):
        self.succeed("share", "sync=http://localhost:8384/rest", "phone")
        saved = {"apis": {"sync": {"url": "http://localhost:8384/rest"}}, "phone": True}
        self.assertEqual(self.config(), saved)
        self.fail_with("needs a name. Write it as NAME=URL", "share", "http://localhost/?a=b")

    def test_nothing_is_saved_if_it_does_not_work(self):
        self.fail_with("It does not exist", "share", "/does/not/exist")
        self.fail_with("not a folder", "share", __file__)
        self.fail_with("NAME=URL", "share", "--api", "http://localhost")
        self.assertFalse(os.path.exists(os.path.join(self.home, "config.json")))

    def test_a_relative_path_is_made_lasting(self):
        notes = self.notes()
        before = os.getcwd()
        os.chdir(os.path.dirname(notes))
        self.addCleanup(os.chdir, before)
        self.succeed("share", "notes")
        self.assertEqual(self.config(), {"folders": [notes]})

    def test_what_is_gone_is_shown(self):
        notes = self.notes()
        self.succeed("share", notes)
        os.rmdir(notes)
        self.fail_with("cannot be shared. It does not exist", "share")
        self.succeed("tools")
        self.succeed("unshare", "notes")

    def test_options_add_to_the_file(self):
        notes, more = self.notes(), self.notes("more")
        self.succeed("share", notes)
        output = self.succeed("call", "--read", more, "list_files")
        self.assertIn("notes/", output)
        self.assertIn("more/", output)
        output = self.succeed("tools", "--write", notes)
        self.assertIn("write_file", output)
        self.fail_with("It does not exist", "tools", "--read", "/does/not/exist")

    def test_settings(self):
        output = self.succeed("config")
        self.assertIn("limits.timeout           30\n", output)
        self.assertEqual(self.succeed("config", "limits.timeout"), "30\n")
        self.assertEqual(self.succeed("config", "limits.timeout", "60"), "limits.timeout = 60\n")
        self.assertEqual(self.config(), {"limits": {"timeout": 60}})
        self.succeed("config", "builtin", "off")
        self.assertNotIn("calculate", self.succeed("tools"))
        self.assertEqual(self.succeed("config", "--unset", "builtin"), "builtin = on\n")
        self.fail_with("Did you mean limits.timeout?", "config", "limits.timeot")
        self.fail_with("expected integer", "config", "limits.timeout", "soon")
        self.fail_with("needs only the name", "config", "--unset", "limits.timeout", "5")
        self.assertEqual(self.config(), {"limits": {"timeout": 60}})

    def test_a_broken_file(self):
        self.succeed("config", "name", "x")
        with open(os.path.join(self.home, "config.json"), "w", encoding="utf-8") as file:
            file.write('{"name": "x"\n "builtin": false}')
        for command in (["tools"], ["share"], ["config"], ["config", "name", "y"]):
            self.fail_with("config.json: line 2: Expecting", *command)

    def test_unknown_settings(self):
        os.makedirs(self.home)
        with open(os.path.join(self.home, "config.json"), "w", encoding="utf-8") as file:
            file.write('{"colour": "red"}')
        self.assertIn("colour is unknown", self.succeed("config"))
        code, _, errors = self.run_command("tools")
        self.assertEqual(code, 0)
        self.assertIn("there is no setting colour", errors)
        self.succeed("config", "name", "y")
        self.assertEqual(self.config(), {"colour": "red", "name": "y"})  # nothing gets lost

    def test_secrets(self):
        self.assertIn("none yet", self.succeed("secret"))
        self.assertNotIn("sesame", self.succeed("secret", "LAMP_KEY", stdin="sesame\n"))
        self.assertEqual(self.succeed("secret"), "LAMP_KEY\n")
        self.assertEqual(read_variables(os.path.join(self.home, "env")), {"LAMP_KEY": "sesame"})
        self.fail_with("nothing was saved", "secret", "OTHER")
        self.fail_with("cannot be the name", "secret", "a-b")
        self.fail_with("remembers what you type here", "secret", "OTHER", "sesame")
        self.succeed("secret", "--unset", "LAMP_KEY")
        self.fail_with("there is no variable", "secret", "--unset", "LAMP_KEY")

    def test_a_plugin_gets_a_secret(self):
        self.write(
            "lamp.py",
            "import os\nfrom hallway import tool\nNEEDS = {'env': ['HALLWAY_T7']}\n"
            "@tool\ndef key():\n    'Shows it.'\n    return os.environ.get('HALLWAY_T7', 'none')\n",
        )
        self.assertEqual(self.succeed("call", "key"), "none\n")
        self.succeed("secret", "HALLWAY_T7", stdin="sesame\n")
        self.addCleanup(os.environ.pop, "HALLWAY_T7", None)
        self.addCleanup(_loaded.clear)
        self.assertEqual(self.succeed("call", "key"), "sesame\n")

    def test_the_password_for_http(self):
        token = self.succeed("token")
        self.assertEqual(self.succeed("token"), token)
        self.assertGreater(len(token), 30)
        self.assertNotEqual(self.succeed("token", "--new"), token)

    def test_errors_are_shown_once(self):
        log.reset()
        _, errors = self.fail_with("It does not exist", "tools", "--read", "/does/not/exist")
        self.assertEqual(errors.count("does not exist"), 1)


# Their own tests are elsewhere.
del CommandCase


if __name__ == "__main__":
    unittest.main()
