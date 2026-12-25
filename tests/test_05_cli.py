"""The commands for prompts."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from unittest import mock

from hallway.client import Client
from hallway.kit import scaffold

from .support import ROOT
from .test_03_cli import CommandCase
from .test_05_chains import FakeModel

GREET = """\
---
title: Greeting
description: |
  Greets somebody.
  In two lines.
arguments:
  name:
    description: Who it is for
    choices: [Ada, Bob]
  mood: {description: How to sound, default: friendly}
---
Greet {{ name }} in a {{ mood }} way.
"""

SORT = """\
---
description: Says what kind of message this is
arguments: {text: The message}
tool: true
---
{% step kind choices=["question", "order"] %}What is this? {{ text }}{% endstep %}
{% if kind == "order" %}Confirm the order.{% else %}Answer the question.{% endif %}
"""


class Prompts(CommandCase):
    def model(self, *answers):
        fake = FakeModel()
        fake.answers = list(answers)
        self.addCleanup(fake.stop)
        return fake

    def test_list(self):
        self.assertIn("There are no prompts yet. Start one with: hall", self.succeed("prompts"))
        self.write("greet.md", GREET)
        self.write("sort.md", SORT)
        self.assertEqual(
            self.succeed("prompts"),
            "greet name= [mood=]  Greets somebody.\n"
            "sort text=  Says what kind of message this is\n",
        )
        [greet, _] = json.loads(self.succeed("prompts", "--json"))
        self.assertEqual(greet["title"], "Greeting")
        self.assertEqual(
            greet["arguments"],
            [
                {
                    "name": "name",
                    "description": "Who it is for (such as Ada, Bob)",
                    "required": True,
                },
                {
                    "name": "mood",
                    "description": "How to sound (friendly if left out)",
                    "required": False,
                },
            ],
        )
        self.assertEqual(self.succeed("disable", "greet"), "greet is switched off.\n")
        self.assertIn("greet  switched off", self.succeed("prompts"))
        self.fail_with("greet is switched off; use: hallway enable greet", "prompt", "greet")
        self.assertEqual(self.succeed("enable", "greet"), "greet is available again.\n")
        self.write("bad.md", "{% if x %}")
        output, errors = self.fail_with("bad.md cannot be loaded: line 1: {% if %} has", "prompts")
        self.assertIn("greet", output)
        self.assertEqual((output + errors).count("bad.md"), 1)

    def test_fill(self):
        self.write("greet.md", GREET)
        self.assertEqual(
            self.succeed("prompt", "greet", "name=Ada"), "Greet Ada in a friendly way.\n"
        )
        raw = json.loads(self.succeed("prompt", "greet", "name=Ada", "mood=silly", "--raw"))
        self.assertEqual(raw["messages"][0]["content"]["text"], "Greet Ada in a silly way.")
        self.fail_with("greet: name is missing (Who it is for", "prompt", "greet")
        self.fail_with("no argument nam. Did you mean name?", "prompt", "greet", "nam=Ada")
        self.fail_with("Unknown prompt: gret. Did you mean greet?", "prompt", "gret")
        self.write("talk.md", "Hi{% assistant %}Hello!{% user %}{% attach 'pic://1' %}Look")
        self.write(
            "pictures.py",
            "from hallway import *\n@resource('pic://{n}', mime_type='image/png')\n"
            "def pic(n: int): return b'123456'",
        )
        self.assertEqual(
            self.succeed("prompt", "talk"),
            "User:\nHi\n\nAssistant:\nHello!\n\nUser:\n[image, image/png, 6 bytes]\n\n"
            "User:\nLook\n",
        )

    def test_plugins(self):
        self.write(
            "plan.py",
            "from hallway import *\n@prompt\ndef plan(ctx, day: str):\n"
            "  'Plans a day.'\n"
            "  return f'Plan {day}, with ' + ctx.ask('With whom?', who=str)['who']",
        )
        code, output, errors = self.run_command("prompt", "plan", "day=Monday", stdin="Ada\n")
        self.assertEqual((code, output), (0, "Plan Monday, with Ada\n"))
        self.assertIn("With whom?", errors)
        self.assertIn("plan(day), a prompt\n    Plans a day.", self.succeed("check", "plan"))

    def test_steps(self):
        self.write("sort.md", SORT)
        fake = self.model('"order"')
        output = self.succeed("prompt", "--model", fake.url, "sort", "text=Two pizzas")
        self.assertEqual(output, "Confirm the order.\n")
        # Without a model, the reader of the prompt cannot decide for the prompt.
        self.fail_with("depends on the answer of a language model", "prompt", "sort", "text=x")
        self.write("facts.md", "{% step facts %}Facts?{% endstep %}Write about: {{ facts }}")
        self.assertIn("Step 1:\nFacts?", self.succeed("prompt", "facts"))

    def test_run(self):
        self.write("greet.md", GREET)
        fake = self.model("Hello Ada!")
        usual = mock.patch("hallway.device.model.DEFAULT_URL", fake.url)
        with usual, mock.patch.dict(os.environ, {"HALLWAY_MODEL_KEY": "secret"}):
            self.assertEqual(self.succeed("prompt", "greet", "name=Ada", "--run"), "Hello Ada!\n")
            # The name after --model is not its address.
            output = self.succeed("prompt", "--run", "--model", "greet", "name=Ada", "--raw")
        self.assertEqual(json.loads(output)["content"]["text"], "Hello Ada!")
        self.assertEqual(fake.asked(), ["Greet Ada in a friendly way."] * 2)
        self.assertEqual(fake.requests[0][1]["Authorization"], "Bearer secret")
        self.succeed("config", "model", fake.url)
        self.assertEqual(self.succeed("prompt", "greet", "name=Ada", "--run"), "Hello Ada!\n")
        fake.finish = "length"
        code, _, errors = self.run_command(
            "prompt", "greet", "name=Ada", "--run", "--model", fake.url
        )
        self.assertEqual(code, 0)
        self.assertIn("(The answer is not complete", errors)
        fake.stop()
        self.fail_with(
            f"There is no language model at {fake.url}. Start it with: hallway llama",
            *("prompt", "greet", "name=Ada", "--run", "--model", fake.url),
        )

    def test_check(self):
        self.write("greet.md", GREET)
        self.write("sort.md", SORT)
        output = self.succeed("check")
        for text in (
            "greet.md\n  greet(name, [mood])\n    Greets somebody.\n",
            "sort.md\n  sort(text)\n    Says what kind",
            "asks a language model for kind; without one, it describes these steps",
            "is a tool as well, which takes about",
        ):
            with self.subTest(text):
                self.assertIn(text, output)
        self.assertNotIn("* ", output)
        self.write("greet.py", "from hallway import *\n@prompt\ndef greet(): 'x'")
        self.assertIn("greet.py also has a prompt named greet", self.succeed("check"))
        self.write(
            "bad.md",
            "{{ call('nowe') }}\n{{ read('device://battery') }}{% include 'gret' %}\n"
            "{{ call('note') }}{{ call('now') }}{% include 'sort' text='x' %}{% attach 'x://y' %}",
        )
        self.write("note.py", "from hallway import *\n@tool\ndef note(): 'x'")
        output, _ = self.fail_with("line 1: There is no tool nowe. Did you mean now?", "check")
        for text in (
            "* Say in its header what it is good for",
            "line 2: There is no device://battery",
            "line 2: There is no prompt gret. Did you mean greet?",
            "line 3: The tool note may change something, so a prompt cannot call it.",
            "line 3: There is no x://y",
            "(More may be there with other options, such as --read or --phone.)",
        ):
            with self.subTest(text):
                self.assertIn(text, output)
        self.assertEqual(output.count("line 3"), 2)
        output, _ = self.fail_with("There is no prompt gret", "check", "bad", "--phone")
        self.assertNotIn("battery", output)
        folder = os.path.join(os.path.realpath(self.tempdir()), "notes")
        os.mkdir(folder)
        self.write(
            "files.md", "---\ndescription: x\n---\n{{ read('notes') }}{{ read('notes/a.md') }}"
        )
        self.fail_with("line 4: There is no notes/a.md, because no folder", "check", "files")
        output, _ = self.fail_with("There is no notes/a.md", "check", "files", "--read", folder)
        self.assertNotIn("no folder", output)
        with open(os.path.join(folder, "a.md"), "w", encoding="utf-8") as file:
            file.write("in a file")
        self.succeed("check", "files", "--read", folder)
        self.assertIn("in a file", self.succeed("prompt", "files", "--read", folder))
        self.assertEqual(self.succeed("read", "notes/a.md", "--read", folder), "in a file\n")
        self.write("worse.md", "---\ntitel: x\n---\n")
        self.fail_with("the unknown name 'titel'. Did you mean title?", "check", "worse")

    def test_new(self):
        output = self.succeed("new", "Morning mail", "-t", "prompt")
        path = os.path.join(self.prompts, "morning_mail.md")
        self.assertIn(f"Created {path}", output)
        self.assertIn("hallway prompt morning_mail", output)
        self.assertEqual(scaffold.example(path).split()[:3], ["hallway", "prompt", "morning_mail"])
        self.fail_with("exists already", "new", "morning_mail", "-t", "steps")


class Values(CommandCase):
    def test_options_that_may_have_a_value(self):
        from hallway.cli import _with_values

        for given, expected in (
            ("prompt --model plan a=1", "prompt --model= plan a=1"),
            ("prompt --model localhost:80 plan", None),
            ("prompt --model localhost plan", None),
            ("prompt --model http://127.0.0.1 plan", None),
            ("prompt plan --model", None),
            ("call --phone phone_status", "call --phone= phone_status"),
            ("call --phone wifi,clipboard x", None),
            ("serve --phone clipbord", None),  # a mistake that gets a better answer later
            ("call x -- --model y", None),
        ):
            with self.subTest(given):
                self.assertEqual(" ".join(_with_values(given.split())), expected or given)
        self.fail_with("the phone cannot share 'clipbord'", "tools", "--phone", "clipbord")


class Serving(CommandCase):
    def test_everything_together(self):
        fake = FakeModel()
        fake.answers = ['"order"']
        self.addCleanup(fake.stop)
        self.write("sort.md", SORT)
        extra = os.path.join(self.tempdir(), "extra")
        os.mkdir(extra)
        with open(os.path.join(extra, "hi.md"), "w", encoding="utf-8") as file:
            file.write("Say hi, it is {{ now('%Y') }}")
        command = [sys.executable, "-m", "hallway", "serve", "--prompts", extra]
        command += ["--model", fake.url, "--log", "error"]
        environment = {**os.environ, "PYTHONPATH": ROOT}
        for protocol in ("modern", "2024-11-05"):
            with (
                self.subTest(protocol),
                Client.stdio(command, env=environment, protocol=protocol, timeout=20) as client,
            ):
                self.assertEqual([p["name"] for p in client.list_prompts()], ["hi", "sort"])
                self.assertIn(
                    "Say hi, it is 2", client.get_prompt("hi")["messages"][0]["content"]["text"]
                )
                result = client.call_tool("sort", {"text": "Two pizzas"})
                self.assertIn("Confirm the order.", result["content"][0]["text"])
        done = subprocess.run(
            [sys.executable, "-m", "hallway", "prompts"],
            env=environment,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual((done.returncode, done.stderr), (0, ""))
