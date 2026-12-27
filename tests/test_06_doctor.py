"""Stage 6: finding out what keeps a server from working well."""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import sys
import unittest
from unittest import mock

from hallway import background, log
from hallway.background import autostart
from hallway.cli import doctor
from hallway.config import Config
from hallway.device import facts, termux
from hallway.device.model import LocalModel
from hallway.errors import CannotAsk, ToolError
from hallway.home import Home

from .support import wait_until
from .test_03_cli import CommandCase
from .test_05_chains import FakeModel
from .test_06_paths import PhoneCase

LAMP = """
NEEDS = {
    "programs": ["surely-missing", "termux-torch"],
    "env": ["LAMP_TOKEN"],
    "read": ["~/lost", "~"],
}
from hallway import tool

@tool
def lamp(on: bool) -> str:
    "Switches the lamp."
    return "done"
"""


class DoctorCase(CommandCase):
    def setUp(self):
        super().setUp()
        self.place = Home(self.home)
        self.addCleanup(facts.forget)
        self.addCleanup(log.reset)
        facts.forget()
        for name, answer in {
            "_read_battery": {},
            "memory": {"total": 8_000_000_000, "available": 4_000_000_000},
            "storage": {"own": {"total": 128e9, "free": 40e9}},
        }.items():
            patch = mock.patch.object(facts, name, return_value=answer)
            setattr(self, name.strip("_"), patch.start())
            self.addCleanup(patch.stop)

    def examine(self, code=None):
        """Returns what it finds, by area."""
        got, output, errors = self.run_command("doctor", "--json")
        self.assertEqual(errors, "")
        found = json.loads(output)
        self.assertEqual(got, int(any(each["kind"] == "fix" for each in found)))
        if code is not None:
            self.assertEqual(got, code, found)
        self.found = found
        return found

    def assertFinds(self, kind, *fragments):
        for each in self.found:
            text = f"{each['text']} | {each['advice']}"
            if each["kind"] == kind and all(fragment in text for fragment in fragments):
                return
        self.fail(f"no {kind} with {fragments} in {json.dumps(self.found, indent=1)}")

    def assertDoesNotFind(self, text):
        self.assertNotIn(text, json.dumps(self.found))


class Everywhere(DoctorCase):
    def setUp(self):
        super().setUp()
        for name in ("is_android", "is_termux"):  # these tests also run on a phone
            patch = mock.patch(f"hallway.device.paths.{name}", return_value=False)
            patch.start()
            self.addCleanup(patch.stop)

    def test_a_new_home(self):
        output = self.succeed("doctor")
        for text in (
            "This computer\n  ok   ",
            f"Python {sys.version.split()[0]}",
            "4.0 GB of 8.0 GB of memory are free",
            "40.0 GB of 128 GB are free for programs",
            "Nothing is set, which is fine",
            "Plugins run in processes of their own",
            "Offers 2 tools, 0 resources, 0 patterns for resources and 0 prompts",
            "It does not run. Programs that need it start it",
            "\nNothing is wrong.\n",
        ):
            self.assertIn(text, output)
        self.assertEqual(os.listdir(self.place.data), [])

    def test_the_battery(self):
        self.read_battery.return_value = {"percent": 15.0, "charging": False}
        self.examine(0)
        self.assertFinds("note", "at 15 %, so the server saves energy", "power.saving_below")
        facts.forget()
        self.read_battery.return_value = {"percent": 15.0, "charging": True}
        self.examine(0)
        self.assertFinds("ok", "at 15 %, and it is charging")

    def test_little_room(self):
        self.memory.return_value = {"total": 8_000_000_000, "available": 400_000_000}
        self.storage.return_value = {"own": {"total": 128e9, "free": 100e6}}
        self.examine(1)
        self.assertFinds("note", "Only 400 MB of 8.0 GB of memory are free")
        self.assertFinds("fix", "Only 100 MB of 128 GB are free for programs")

    def test_a_home_that_cannot_be_used(self):
        with open(self.home, "w", encoding="utf-8"):
            pass
        self.examine(1)
        self.assertFinds("fix", "cannot be used: ")
        self.assertEqual(
            [each["text"] for each in self.found if each["text"] == "Skipped"], ["Skipped"] * 4
        )

    def test_a_home_that_others_can_read(self):
        os.mkdir(self.home, 0o755)
        os.chmod(self.home, 0o755)
        self.examine(0)
        self.assertFinds("note", "Other users may look into", "chmod 700")

    def test_a_mistake_in_the_settings(self):
        self.place.create()
        with open(self.place.config, "w", encoding="utf-8") as file:
            file.write('{"limits": {"timeout": "x"}}')
        self.examine(1)
        self.assertFinds("fix", "config.json: limits.timeout: expected integer")

    def test_what_is_shared(self):
        notes = os.path.realpath(self.tempdir())
        database = os.path.join(notes, "songs.db")
        with contextlib.closing(sqlite3.connect(database)) as db:
            db.execute("CREATE TABLE songs (title)")
        self.place.create()
        config = Config.read(self.place.config)
        config.add("folder", {"path": notes, "name": "notes"})
        config.add("folder", {"path": "/surely/missing"})
        config.add("database", {"path": database, "name": "songs"})
        config.write()
        with open(self.place.config, encoding="utf-8") as file:
            values = json.load(file)
        with open(self.place.config, "w", encoding="utf-8") as file:
            json.dump({**values, "colour": "blue"}, file)
        self.examine(1)
        self.assertFinds("ok", "Shares the folder notes")
        self.assertFinds("ok", "Shares the database songs")
        self.assertFinds("fix", "/surely/missing")
        self.assertFinds("note", "says something about colour, which this version ignores")

    def test_plugins_and_prompts(self):
        self.write("lamp.py", LAMP)
        self.write("broken.py", "import surely_missing")
        self.write("plan.md", "{{ what")
        with mock.patch.dict(os.environ):
            os.environ.pop("LAMP_TOKEN", None)
            self.examine(1)
        self.assertFinds("fix", "broken.py", "surely_missing")
        self.assertFinds("fix", "plan.md", "line 1")
        self.assertFinds("fix", "lamp.py needs the program surely-missing, which is missing")
        self.assertFinds("note", "lamp.py would like to know $LAMP_TOKEN", "hallway secret LAMP")
        self.assertFinds("note", "lamp.py wants to use ~/lost. It does not exist")
        self.assertDoesNotFind("wants to use ~. ")
        self.assertFinds("ok", "Offers 3 tools")

    def test_no_processes(self):
        with mock.patch("subprocess.Popen", side_effect=PermissionError(1, "forbidden")):
            self.examine(0)
        self.assertFinds("note", "plugins run inside the server")
        with mock.patch("hallway.sandbox.pool._LEAST_MB", 10_000):
            self.examine(1)
        self.assertFinds("fix", "Plugins cannot be started", "MB are left on the phone")

    def test_a_model(self):
        model = FakeModel()
        self.addCleanup(model.stop)
        self.place.create()
        config = Config.read(self.place.config)
        config.set("model", model.url)
        config.write()
        about = {
            "model_path": "/models/gemma-3-4b-it-Q8_0.gguf",
            "default_generation_settings": {"n_ctx": 8192},
            "chat_template_caps": {"supports_tools": False},
            "is_sleeping": False,
        }
        model.pages["/props"] = 200, about
        self.examine(0)
        self.assertFinds("ok", "gemma-3-4b-it-Q8_0.gguf answers at ", "room for 8192 tokens | ")
        self.assertFinds("note", "Its chat template knows nothing about tools")
        model.pages["/props"] = 200, {**about, "is_sleeping": True}
        self.examine(0)
        self.assertFinds("ok", "room for 8192 tokens, and rests until the next question")
        model.pages["/props"] = 401, {"error": {"message": "Invalid API Key"}}
        self.examine(1)
        self.assertFinds("fix", "The language model needs a key")
        config.set("model", "http://127.0.0.1:9")
        config.write()
        self.examine(0)
        self.assertFinds("note", "There is no language model at http://127.0.0.1:9")

    def test_a_model_that_is_not_used_yet(self):
        model = FakeModel()
        self.addCleanup(model.stop)
        model.pages["/v1/models"] = 200, {"data": [{"id": "models/tiny.gguf"}]}
        with mock.patch("hallway.device.model.DEFAULT_URL", model.url):
            self.examine(0)
        self.assertFinds("ok", f"tiny.gguf answers at {model.url}")
        self.assertFinds("note", "could ask this model as well", "hallway config model on")


class Background(DoctorCase):
    def setUp(self):
        super().setUp()
        self.place.create()
        config = Config.read(self.place.config)
        config.set("background.http", False)
        config.write()
        self.addCleanup(background.stop, self.home)

    def test_it_runs(self):
        background.start(self.home)
        self.examine(0)
        self.assertFinds("ok", "It runs as process")
        with open(self.place.config, "w", encoding="utf-8") as file:
            file.write("{")
        self.examine(1)
        problems = [each for each in self.found if each["area"] == "Server in the background"]
        self.assertIn("line 1", problems[1]["text"])

    def test_it_is_old_or_silent(self):
        state = {"pid": 5, "since": 0, "version": "0.0.1", "problems": {}}
        with mock.patch("hallway.background.control.status", return_value=state):
            self.examine(0)
            self.assertFinds("note", "still has version 0.0.1", "hallway restart")
            del state["since"]
            self.examine(1)
            self.assertFinds("fix", "process 5, but does not answer")

    def test_it_was_ended(self):
        background.start(self.home)
        os.kill(background.status(self.home)["pid"], 9)
        wait_until(lambda: background.status(self.home) is None)
        self.examine(0)
        self.assertFinds("look", "although nobody has stopped it", "background: running")


class Phone(PhoneCase, DoctorCase):
    def setUp(self):
        super().setUp()
        self.home = os.path.join(self.user, ".hallway")
        self.place = Home(self.home)
        self.plugins, self.prompts = self.place.plugins, self.place.prompts
        self.programs = self.folder("programs")
        patch = mock.patch.dict(os.environ, {"PATH": self.programs, "HALLWAY_HOME": self.home})
        patch.start()
        self.addCleanup(patch.stop)
        self.addCleanup(termux.forget_silence)
        self.properties = {
            "ro.build.version.release": "14",
            "ro.product.manufacturer": "Fairphone",
            "ro.product.model": "FP5",
        }

    write = CommandCase.write

    def program(self, name, code):
        path = os.path.join(self.programs, name)
        with open(path, "w", encoding="utf-8") as file:
            file.write(f"#!{sys.executable}\nimport sys\n{code}\n")
        os.chmod(path, 0o755)

    def answer_properties(self):
        self.program("getprop", f"print({self.properties!r}.get(sys.argv[1], ''))")

    def test_everything_is_set_up(self):
        self.properties["persist.sys.fflag.override." + doctor._WATCHES_PROCESSES] = "false"
        self.answer_properties()
        self.program("termux-battery-status", "print('{\"percentage\": 80}')")
        self.examine(0)
        self.assertEqual(self.found[0]["area"], "This phone")
        self.assertIn("Fairphone FP5, Android 14, ", self.found[0]["text"])
        self.assertFinds("ok", "Termux 0.118.3")
        self.assertFinds("ok", "Termux:API answers")
        self.assertFinds("ok", "Android does not restrict child processes")
        self.assertFinds("ok", "Shared files such as documents: and downloads: can be read")
        self.assertFinds("look", "to save energy", "Unrestricted")

    def test_child_processes(self):
        self.answer_properties()
        self.examine()
        self.assertFinds("look", "signal 9", "developer options")
        facts.forget()
        self.program("settings", "print('false' if sys.argv[1:3] == ['get', 'global'] else 1)")
        self.examine()
        self.assertFinds("ok", "Android does not restrict child processes")
        for version, text in (("13", "adb shell"), ("11", None)):
            facts.forget()
            self.properties["ro.build.version.release"] = version
            self.answer_properties()
            self.program("settings", "sys.exit('not allowed')")
            self.examine()
            if text:
                self.assertFinds("look", "signal 9", text)
            else:
                self.assertDoesNotFind("signal 9")

    def test_termux_api(self):
        self.examine()
        self.assertFinds("note", "Termux:API is not installed", "pkg install termux-api")
        self.program("termux-battery-status", "import time; time.sleep(5)")
        real = termux.call
        with mock.patch.object(termux, "call", lambda *a, **_: real(*a, seconds=0.2)):
            self.examine(1)
        self.assertFinds("fix", "does not answer. Is the app Termux:API installed")

    def test_storage(self):
        with mock.patch(
            "hallway.device.paths._try",
            side_effect=lambda path: PermissionError(13, "x") if self.shared in path else None,
        ):
            self.examine(1)
        self.assertFinds("fix", "Termux may not use the shared storage any more")

    def test_a_home_on_shared_storage(self):
        with mock.patch.dict(os.environ, {"HALLWAY_HOME": f"{self.shared}/hallway"}):
            self.examine(1)
        self.assertFinds("fix", "cannot be the home of a server")

    def test_missing_programs(self):
        self.write("lamp.py", LAMP)
        self.examine(1)
        self.assertFinds("fix", "termux-torch, which is missing", "pkg install termux-api")
        self.assertFinds("fix", "surely-missing, which is", "pkg install surely-missing")

    def test_starting_with_the_phone(self):
        self.assertFalse(autostart.is_on())
        os.makedirs(os.path.dirname(autostart.script()))
        with open(autostart.script(), "w", encoding="utf-8"):
            pass
        self.examine()
        self.assertFinds("look", "Termux:Boot")

    def test_another_app(self):
        with mock.patch("hallway.device.paths.is_termux", return_value=False):
            self.examine()
        self.assertFinds("note", "This is not Termux")


class Models(unittest.TestCase):
    """What the server of a language model says about it."""

    def setUp(self):
        self.server = FakeModel()
        self.addCleanup(self.server.stop)
        self.model = LocalModel(self.server.url)

    def test_llama_server(self):
        self.server.pages["/props"] = (
            200,
            {
                "model_alias": "gemma",
                "model_path": "/x/y.gguf",
                "default_generation_settings": {"n_ctx": 4096},
                "chat_template_caps": {"supports_tools": True, "supports_system_role": True},
                "modalities": {"vision": False, "audio": False},
            },
        )
        self.assertEqual(
            self.model.about(),
            {"name": "gemma", "context": 4096, "tools": True, "system": True, "images": False},
        )

    def test_others(self):
        self.server.pages["/v1/models"] = 200, {"data": [{"id": "org/tiny"}]}
        self.assertEqual(self.model.about(), {"name": "tiny"})
        self.assertEqual(LocalModel(self.server.url, model="big").about(), {"name": "big"})

    def test_problems(self):
        for page, text in (
            ((200, b"<html>"), "is not a language model"),
            ((200, []), "is not a language model"),
            ((503, {"error": {"message": "Loading model"}}), "not ready yet"),
            ((401, {}), "needs a key"),
        ):
            self.server.pages["/props"] = page
            with self.subTest(text), self.assertRaisesRegex(ToolError, text):
                self.model.about()
        with self.assertRaisesRegex(CannotAsk, "There is no language model at"):
            LocalModel("http://127.0.0.1:9").about()


if __name__ == "__main__":
    unittest.main()
