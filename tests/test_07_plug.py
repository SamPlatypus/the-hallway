"""Stage 7: ``hallway plug`` and what the other commands say about connectors."""

from __future__ import annotations

import contextlib
import json
import os
import re
import signal
import socket
import sys
import textwrap
import unittest

from hallway import background
from hallway.background.lock import holder
from hallway.config import Config
from hallway.errors import HallwayError
from hallway.home import Home

from .support import ROOT, SHELL, wait_until
from .test_03_cli import CommandCase
from .test_06_doctor import DoctorCase

NOTES = f'''
import sys
sys.path.insert(0, {ROOT!r})
from hallway import Hallway

app = Hallway("Notes", "1.2", governor=False, resource_tools=False)

@app.tool(read_only=True)
def search(text: str) -> str:
    """Looks for a note."""
    return "none about " + text

@app.tool
def write(text: str) -> str:
    """Writes a note.

    With more details."""
    return "written"

@app.resource("note://all")
def everything() -> str:
    return "nothing"

if __name__ == "__main__":
    app.run()
'''

LAMP = '''
from typing import Annotated
from hallway import Connector, ConfigError, Field, tool

class Lamp(Connector):
    """The lamp in my room."""

    address: Annotated[str, Field("Where it is")]
    level: int = 5

    def open(self):
        if self.address == "nowhere":
            raise OSError(5, "The lamp has no power")

    @tool(destructive=False)
    def switch(self, on: bool) -> str:
        """Turns it on or off."""
        return "done"
'''


class PlugCase(CommandCase):
    def setUp(self):
        super().setUp()
        self.place = Home(self.home)
        self.work = os.path.realpath(self.tempdir())
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.work)
        with open("notes.py", "w", encoding="utf-8") as file:
            file.write(NOTES)

    def settings(self):
        return Config.read(self.place.config)["connectors"]

    def write_lamp(self, source=LAMP):
        os.makedirs(self.place.connectors, exist_ok=True)
        with open(os.path.join(self.place.connectors, "lamp.py"), "w", encoding="utf-8") as file:
            file.write(source)


class Plugging(PlugCase):
    def test_another_server(self):
        output = self.succeed("plug", "notes", "timeout=20", "--", sys.executable, "notes.py")
        self.assertIn("Plugged in: notes (Notes 1.2)\n", output)
        self.assertIn("  notes_search  Looks for a note.\n  notes_write   Writes a note.\n", output)
        self.assertIn("  1 resource\n", output)
        self.assertEqual(
            self.settings()["notes"],
            {"command": sys.executable, "args": ["notes.py"], "cwd": self.work, "timeout": 20},
        )
        os.chdir("/")  # it has to work from everywhere
        self.assertEqual(self.succeed("call", "notes_search", "text=x"), "none about x\n")
        # More settings are added to what is there.
        self.succeed("plug", "notes", "tools=search", "env.KEY=5", "timeout=")
        self.assertEqual(self.settings()["notes"]["tools"], ["search"])
        self.assertEqual(self.settings()["notes"]["env"], {"KEY": "5"})
        self.assertNotIn("timeout", self.settings()["notes"])
        self.assertEqual(self.settings()["notes"]["cwd"], self.work)

    def test_a_program(self):
        with open("backup.sh", "w") as file:
            file.write(f'#!{SHELL}\necho "saved $1"\n')
        os.chmod("backup.sh", 0o755)
        output = self.succeed("plug", "backup", "run=./backup.sh {what}", "arguments.what=What")
        self.assertIn("  backup  Runs", output)
        self.assertEqual(
            self.settings()["backup"],
            {"run": "./backup.sh {what}", "arguments": {"what": "What"}, "cwd": self.work},
        )
        self.assertEqual(self.succeed("call", "backup", "what=it"), "saved it\n")

    def test_a_web_service(self):
        """That there are requests tells it from another MCP server."""
        self.run_command(
            *("plug", "lamp", "http://127.0.0.1:1", "--anyway"),
            *("requests.switch=PUT /light/{room}/{state}", "headers.Authorization=Bearer x"),
        )
        self.assertEqual(
            self.settings()["lamp"],
            {
                "url": "http://127.0.0.1:1",
                "requests": {"switch": "PUT /light/{room}/{state}"},
                "headers": {"Authorization": "Bearer x"},
            },
        )
        self.assertIn("lamp_switch", self.succeed("tools"))

    def test_options_in_between(self):
        self.write_lamp()
        self.succeed("plug", "--anyway", "lamp", "--log", "error", "address=here", "level=3")
        self.assertEqual(self.settings(), {"lamp": {"address": "here", "level": 3}})
        code, _, errors = self.run_command("plug", "lamp", "level=4", "--anywhere", "level=5")
        self.assertEqual(code, 2)
        self.assertIn("unrecognized arguments: --anywhere", errors)

    def test_what_sends_events(self):
        output = self.succeed("plug", "morning", "clock", "at=07:00,19:30", "days=mon-fri")
        self.assertRegex(output, r"sends morning.due\n  next \d{4}-\d\d-\d\d (07:00|19:30)\n")
        self.assertIn("Start one with: hallway start", output)
        self.assertEqual(
            self.settings()["morning"], {"use": "clock", "at": "07:00,19:30", "days": "mon-fri"}
        )
        os.mkdir("scans")
        output = self.succeed("plug", "scans", "folder", "path=scans", "pattern=*.pdf,*.jpg")
        self.assertIn("sends scans.added, scans.changed, scans.removed\n  files 0", output)
        self.assertEqual(self.settings()["scans"]["path"], os.path.join(self.work, "scans"))
        self.assertEqual(self.settings()["scans"]["pattern"], "*.pdf,*.jpg")

    def test_a_kind_of_ones_own(self):
        self.write_lamp()
        output = self.succeed("plug", "lamp", "address=here")
        self.assertIn("Plugged in: lamp (lamp)\n  lamp_switch  Turns it on or off.\n", output)
        self.assertEqual(self.settings()["lamp"], {"address": "here"})
        self.succeed("plug", "bedroom", "lamp", "address=there", "level=7", "disabled=on")
        self.assertEqual(
            self.settings()["bedroom"],
            {"use": "lamp", "address": "there", "level": 7, "disabled": True},
        )
        output = self.succeed("plug", "bedroom", "disabled=")
        self.assertIn("bedroom_switch", output)
        self.assertEqual(self.succeed("call", "bedroom_switch", "on=true"), "done\n")
        self.assertIn("lamp", self.succeed("check", "lamp"))

    def test_a_socket(self):
        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind("door")
            self.fail_with("Not plugged in: door", "plug", "door", "door")
        self.succeed("plug", "door", "door", "disabled=on")
        self.assertEqual(self.settings()["door"], {"socket": f"{self.work}/door", "disabled": True})

    def test_what_does_not_work(self):
        self.write_lamp()
        self.fail_with(
            "lamp cannot be used: The lamp has no power", "plug", "lamp", "address=nowhere"
        )
        output, _ = self.fail_with("Not plugged in: lamp", "plug", "lamp", "address=nowhere")
        self.assertIn("To do it anyway, add --anyway", output)
        self.assertEqual(self.settings(), {})
        code, output, errors = self.run_command("plug", "lamp", "address=nowhere", "--anyway")
        self.assertEqual(code, 0)
        self.assertIn("Plugged in: lamp", output)
        self.assertIn("The lamp has no power", errors)
        self.assertEqual(self.settings(), {"lamp": {"address": "nowhere"}})
        self.fail_with(
            "notes has no tool serch. Others are: search, write",
            *("plug", "notes", "tools=serch", "--", sys.executable, "notes.py"),
        )

    def test_mistakes(self):
        self.write_lamp()
        for arguments, problem in (
            (["x"], "it is not clear what x is. After the name comes its address, or -- and"),
            (["a b", "clock"], "'a b' cannot be a name. Such as: my-lamp"),
            (["x", "clock", "folder"], "folder is too much"),
            (["x", "clock", "--", "ls"], "clock is too much"),
            (["x", "clock"], "x: either at or every is needed"),
            (["x", "clock", "at=7"], "x: at has to be a time of day"),
            (["x", "clock", "att=7:00"], "there is no setting att. Did you mean at?"),
            (["lamp", "address=here", "level=high"], "level"),
            (["lamp"], "lamp: address is missing: Where it is"),
            (["x", "https://8.8.8.8/mcp"], "is in the internet"),
            (["x", "lmap", "address=x"], "there is no kind of connector called lmap"),
            (["x", "run=ls {a}", "cwd=$NO_SUCH_VARIABLE"], "NO_SUCH_VARIABLE"),
        ):
            with self.subTest(arguments):
                self.fail_with(problem, "plug", *arguments)
        self.assertEqual(self.settings(), {})

    def test_the_list(self):
        self.write_lamp()
        output = self.succeed("plug")
        self.assertNotIn("Plugged in", output)
        for text in ("  clock    Sends an event at certain", "  lamp     The lamp in my room."):
            self.assertIn(text, output)
        self.succeed("plug", "lamp", "address=here")
        self.succeed("plug", "other", "lamp", "address=x", "disabled=on")
        self.run_command("plug", "dark", "lamp", "address=nowhere", "--anyway")
        output = self.succeed("plug")
        self.assertRegex(output, r"lamp +lamp +1 tool")
        self.assertRegex(output, r"other +lamp +switched off")
        self.assertRegex(output, r"dark +lamp +")

    def test_about(self):
        self.write_lamp()
        output = self.succeed("plug", "--about", "lamp")
        self.assertIn("lamp: The lamp in my room.", output)
        self.assertIn("  address\n      Where it is (needed)\n", output)
        self.assertIn("  disabled\n", output)
        self.assertIn("(usually 1h)", self.succeed("plug", "--about", "clock"))
        self.fail_with("there is no kind of connector called x", "plug", "--about", "x")

    def test_many_tools(self):
        os.makedirs(self.plugins, exist_ok=True)
        with open(os.path.join(self.plugins, "many.py"), "w") as file:
            for number in range(12):
                file.write(f"from hallway import tool\n@tool\ndef t{number}(): pass\n")
        self.write_lamp()
        output = self.succeed("plug", "lamp", "address=here")
        self.assertIn("Small models get confused", output)

    def test_unplugging(self):
        self.write_lamp()
        self.succeed("plug", "lamp", "address=here")
        self.succeed("plug", "other", "lamp", "address=x")
        self.fail_with(
            "nothing with the name lmap is plugged in. There are: lamp, other", "unplug", "lmap"
        )
        self.assertEqual(self.succeed("unplug", "lamp", "other"), "Unplugged: lamp, other\n")
        self.assertEqual(self.settings(), {})
        self.assertNotIn("lamp_switch", self.succeed("tools"))
        self.fail_with("nothing with the name lamp is plugged in.", "unplug", "lamp")


class Pasting(PlugCase):
    """What the documentation of an MCP server says for other programs."""

    def paste(self, given, *arguments, stdin=False):
        text = json.dumps(given)
        more = (*arguments, "--anyway")
        if stdin:
            return self.run_command("plug", *more, "--json", stdin=text)
        return self.run_command("plug", *more, "--json", text)

    def test_several(self):
        notes = {
            "command": sys.executable,
            "args": ["notes.py"],
            "env": {"API_KEY": "${input:api-key}"},
            "alwaysAllow": ["x"],
            "disabled": True,
        }
        other = {"type": "http", "url": "http://127.0.0.1:1/mcp", "timeout": 60000}
        code, output, errors = self.paste({"mcpServers": {"@acme/my notes": notes, "other": other}})
        self.assertEqual(code, 0)
        self.assertIn("other cannot be used: cannot connect", errors)
        self.assertIn("my-notes: ignored alwaysAllow", errors)
        self.assertIn("Plugged in: my-notes (mcp, but switched off)", output)
        self.assertEqual(
            self.settings(),
            {
                "my-notes": {
                    "command": sys.executable,
                    "args": ["notes.py"],
                    "env": {"API_KEY": "${API_KEY}"},
                    "disabled": True,
                    "cwd": self.work,
                },
                "other": {"type": "http", "url": "http://127.0.0.1:1/mcp", "timeout": 60},
            },
        )

    def test_other_forms(self):
        one = {"command": sys.executable, "args": ["notes.py"]}
        for given, name, expected in (
            (one, "mine", "mine"),
            (one, None, "server"),
            ({"notes": one}, None, "notes"),
            ({"notes": one}, "mine", "mine"),
            ({"servers": {"notes": one}}, None, "notes"),
            ({"context_servers": {"notes": one}}, None, "notes"),
        ):
            with self.subTest(given, name=name):
                code, _, errors = self.paste(given, *filter(None, [name]), stdin=True)
                self.assertEqual((code, errors), (0, ""))
                self.assertEqual(list(self.settings()), [expected])
                self.succeed("unplug", expected)

    def test_mistakes(self):
        for text, problem in (
            ("{", "this is not JSON"),
            ("[]", "this is not like"),
            ('{"a": 5}', "this is not like"),
            ('{"---": {"command": "x"}}', "'---' cannot be a name"),
            ('{"a": {"args": []}}', "it is not clear what it is"),
        ):
            with self.subTest(text):
                self.fail_with(problem, "plug", "--json", text)


class WithAServer(PlugCase):
    """The server in the background notices what is plugged in."""

    def setUp(self):
        super().setUp()
        self.place.create()
        config = Config.read(self.place.config)
        config.set("background.http", False)
        config.write()
        self.write_lamp()
        self.addCleanup(self.stop)
        background.start(self.home)

    def stop(self):
        pid = holder(self.place.lock)
        if pid is not None:
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
            wait_until(lambda: holder(self.place.lock) is None, what="the end of the server")

    def test_everything(self):
        output = self.succeed("plug", "lamp", "address=here")
        self.assertIn("The server in the background", output)
        with background.client(self.home) as client:
            self.assertIn("lamp_switch", [each["name"] for each in client.list_tools()])
        self.assertRegex(self.succeed("status"), r"Plugged +lamp\n")
        self.assertRegex(self.succeed("plug"), r"lamp +lamp +1 tool")
        # The same again: the server sees no difference, but is asked to look.
        self.succeed("plug", "lamp")
        self.write_lamp(LAMP.replace("def switch", "def turn"))
        self.succeed("plug", "lamp")
        with background.client(self.home) as client:
            self.assertIn("lamp_turn", [each["name"] for each in client.list_tools()])
        self.run_command("plug", "lamp", "address=nowhere", "--anyway")
        problem = re.compile("Problem +lamp: The lamp has no power")
        wait_until(lambda: problem.search(self.run_command("status")[1]), what="the problem")
        with self.assertRaisesRegex(HallwayError, "lamp cannot be used: The lamp has no power"):
            background.refresh("lamp", self.home)
        self.succeed("unplug", "lamp")
        self.assertNotIn("Plugged", self.succeed("status"))
        with self.assertRaisesRegex(HallwayError, "lamp is not plugged in"):
            background.refresh("lamp", self.home)
        self.stop()
        self.assertFalse(background.refresh("lamp", self.home))


class Checking(PlugCase):
    def test_a_connector(self):
        self.write_lamp()
        output = self.succeed("check")
        self.assertIn("lamp.py", output)
        self.assertIn("runs inside the server, so it may do whatever you may do", output)
        self.assertIn("address", output)
        self.assertIn("switch", output)
        self.write_lamp("class (")
        self.fail_with("lamp.py", "check", "lamp")
        self.write_lamp("from hallway import Connector")
        self.fail_with("contains no class that derives", "check")


class Examining(DoctorCase):
    def write(self, source):
        os.makedirs(self.place.connectors, exist_ok=True)
        with open(os.path.join(self.place.connectors, "lamp.py"), "w", encoding="utf-8") as file:
            file.write(textwrap.dedent(source))

    def test_what_is_plugged_in(self):
        self.write(LAMP)
        config = Config.read(self.place.config)
        config.plug("lamp", {"address": "here"})
        config.plug("dark", {"use": "lamp", "address": "nowhere"})
        config.plug("off", {"use": "lamp", "address": "x", "disabled": True})
        config.plug("typo", {"use": "lamp", "adress": "x"})
        self.place.create()
        config.write()
        texts = [each["text"] for each in self.examine() if each["area"] == "Plugged in"]
        found = "\n".join(texts)
        self.assertRegex(found, r"lamp works and offers 1 thing \(\d+ ms\)")
        self.assertIn("The lamp has no power", found)
        self.assertIn("off is switched off", found)
        self.assertIn("address is missing", found)


if __name__ == "__main__":
    unittest.main()
