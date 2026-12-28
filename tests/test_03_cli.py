"""The ``hallway`` command and the templates."""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import unittest
from unittest import mock

from hallway import __version__
from hallway.cli import main, terminal
from hallway.client import Client
from hallway.errors import TransportError
from hallway.home import Home
from hallway.kit import scaffold

from .support import ROOT, ServerCase, python_command, wait_until


class CommandCase(ServerCase):
    def setUp(self):
        super().setUp()
        self.home = os.path.join(os.path.realpath(self.tempdir()), "home")
        self.plugins = os.path.join(self.home, "plugins")
        self.prompts = os.path.join(self.home, "prompts")
        variables = {"HALLWAY_HOME": self.home, "NO_COLOR": "1", "COLUMNS": "90"}
        patch = mock.patch.dict(os.environ, variables)
        patch.start()
        self.addCleanup(patch.stop)

    def run_command(self, *arguments, stdin=""):
        """Returns the exit code, the output and the errors."""
        output, errors = io.StringIO(), io.StringIO()
        with (
            contextlib.redirect_stdout(output),
            contextlib.redirect_stderr(errors),
            mock.patch.object(sys, "stdin", io.StringIO(stdin)),
        ):
            try:
                code = main(arguments)
            except SystemExit as exc:  # argparse
                code = exc.code
        return code, output.getvalue(), errors.getvalue()

    def succeed(self, *arguments, stdin=""):
        code, output, errors = self.run_command(*arguments, stdin=stdin)
        self.assertEqual(code, 0, output + errors)
        return output

    def fail_with(self, text, *arguments):
        code, output, errors = self.run_command(*arguments)
        self.assertNotEqual(code, 0)
        self.assertIn(text, output + errors)
        self.assertNotIn("Traceback", errors)
        return output, errors

    def write(self, name, source):
        folder = self.prompts if name.endswith(".md") else self.plugins
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, name), "w", encoding="utf-8") as file:
            file.write(source)


DEMO = '''
from typing import Annotated
from hallway import tool, ToolError, Image

NEEDS = {"read": ["~/notes"]}

@tool(read_only=True)
def add(a: Annotated[int, "The first"], b: Annotated[int, "The second"] = 1) -> int:
    """Adds two numbers."""
    print("adding")
    return a + b

@tool
def ask(ctx, a, b, c, d, e, f, where: dict):
    ctx.progress(1, 2, "asking")
    ctx.log({"note": 1})
    return ctx.ask("Which?", color=str)

@tool
def draw(ctx):
    return ["Look:", Image(b"\\x89PNG"), ctx.sample("A word?")]
'''


class Commands(CommandCase):
    def test_help_and_version(self):
        self.assertIn("serve", self.succeed("--help"))
        self.assertIn("--http", self.succeed("serve", "--help"))
        self.assertIn(__version__, self.succeed("--version"))
        self.assertEqual(self.run_command()[0], 2)
        self.assertEqual(self.run_command("dance")[0], 2)

    def test_commands_that_do_not_exist(self):
        code, output, errors = self.run_command("strat")
        self.assertEqual((code, output), (2, ""))
        self.assertEqual(errors, "hallway: there is no command strat. Did you mean start?\n")
        code, _, errors = self.run_command("xyzzy", "--home", self.home)
        self.assertEqual(code, 2)
        self.assertIn("there is no command xyzzy. This shows all: hallway --help", errors)
        code, output, errors = self.run_command()
        self.assertEqual((code, errors), (2, ""))
        self.assertIn("Local tools for the language model on your phone", output)

    def test_check(self):
        self.assertIn("There is nothing in", self.succeed("check"))
        self.write("demo.py", DEMO)
        output = self.succeed("check")
        for text in (
            "demo.py\n  starts in",
            " MB\n",
            "may read ~/notes",
            "add(a, [b])\n    Adds two numbers.",
            "tokens of the model's memory",
            "* It has 7 parameters.",
            "* Without a description: a, b, c, d, e, f, where.",
            "* Small models often get nested parameters wrong: where.",
            "* It has no description.",
            "* Say whether it changes anything",
        ):
            with self.subTest(text):
                self.assertIn(text, output)
        self.write("other.py", "from hallway import tool\n@tool\ndef add(): pass")
        self.write("bad.py", "def")
        self.write("empty.py", "")
        self.fail_with("SyntaxError: invalid syntax (bad.py, line 1)", "check", "bad")
        self.assertIn("It offers nothing", self.succeed("check", "empty.py"))
        code, output, _ = self.run_command("check")
        self.assertEqual(code, 1)
        self.assertIn("demo.py also has a tool named add", output)
        self.fail_with("there is no plugin or prompt lost in", "check", "lost")

    def test_call(self):
        self.write("demo.py", DEMO)
        code, output, errors = self.run_command("call", "add", "a=1", "b=2")
        self.assertEqual((code, output), (0, "3\n"))
        self.assertIn("| demo.py: adding", errors)
        self.assertEqual(self.succeed("call", "add", "--json", '{"a": 5}'), "6\n")
        raw = json.loads(self.succeed("call", "add", "a=1", "--raw"))
        self.assertEqual(raw["structuredContent"], 2)
        self.fail_with("The arguments for add are not right", "call", "add")
        self.fail_with("Unknown tool: ad. Did you mean add?", "call", "ad")
        self.fail_with("write NAME=VALUE", "call", "add", "5")
        self.fail_with("--json: ", "call", "add", "--json", "{")
        self.fail_with("--json needs an object", "call", "add", "--json", "[1]")

    def test_questions_at_the_terminal(self):
        self.write("demo.py", DEMO)
        values = [f"{name}=1" for name in "abcdef"]
        code, output, errors = self.run_command(
            "call", "ask", *values, "where={}", stdin="\nblue\n"
        )
        self.assertEqual((code, output), (0, '{"color": "blue"}\n'))
        self.assertIn("Which?\ncolor: An answer is needed.\ncolor: ", errors)
        self.assertIn("1 of 2 asking", errors)
        self.assertIn('info: {"note": 1}', errors)
        output = self.succeed("call", "draw", stdin="hello\n")
        self.assertEqual(output, "Look:\n[image, image/png, 6 bytes]\nhello\n")

    def test_tools_and_switches(self):
        self.write("demo.py", DEMO)
        output = self.succeed("tools")
        self.assertEqual(
            [line.split()[0] for line in output.splitlines()],
            ["add", "ask", "calculate", "draw", "now"],
        )
        self.assertIn("add        Adds two numbers.", output)
        self.assertEqual(self.succeed("disable", "add"), "add is switched off.\n")
        self.assertIn("add        switched off", self.succeed("tools"))
        shown = json.loads(self.succeed("tools", "--json"))
        self.assertEqual([t["name"] for t in shown], ["ask", "calculate", "draw", "now"])
        self.fail_with("add is switched off; use: hallway enable add", "call", "add", "a=1")
        self.assertEqual(self.succeed("enable", "add"), "add is available again.\n")
        self.assertEqual(self.succeed("call", "add", "a=1"), "2\n")
        # What only exists with certain options can be switched off as well.
        self.assertIn("There is nothing with this name now", self.succeed("disable", "nothing"))
        self.succeed("enable", "nothing")
        self.fail_with("there is nothing named nothing", "enable", "nothing")
        self.write("bad.py", "def")
        output, _ = self.fail_with("bad.py cannot be loaded: SyntaxError", "tools")
        self.assertIn("add", output)

    def test_home(self):
        other = os.path.join(self.tempdir(), "other")
        self.succeed("new", "thing", "--home", other)
        self.assertTrue(os.path.exists(os.path.join(other, "plugins", "thing.py")))
        self.assertFalse(os.path.exists(self.home))
        self.assertEqual(os.stat(other).st_mode & 0o777, 0o700)
        with mock.patch.dict(os.environ):
            del os.environ["HALLWAY_HOME"]
            self.assertEqual(Home().path, os.path.expanduser("~/.hallway"))
        home = Home(other)
        token = home.read_token()
        self.assertEqual(home.read_token(), token)
        self.assertEqual(len(token), 32)
        self.assertEqual(os.stat(home.token).st_mode & 0o777, 0o600)

    def test_a_reader_that_goes_away(self):
        with mock.patch("hallway.cli.develop.tools", side_effect=BrokenPipeError):
            self.assertEqual(self.run_command("tools")[0], 141)
        with mock.patch("hallway.cli.develop.tools", side_effect=KeyboardInterrupt):
            self.assertEqual(self.run_command("tools")[0], 130)
        read_end, write_end = os.pipe()
        os.close(read_end)
        done = subprocess.run(
            [sys.executable, "-m", "hallway", "tools"],
            env={**os.environ, "PYTHONPATH": ROOT},
            stdout=write_end,
            stderr=subprocess.PIPE,
            text=True,
            timeout=30,
        )
        os.close(write_end)
        self.assertEqual((done.returncode, done.stderr), (141, ""))


class Forms(ServerCase):
    def answer(self, properties, *lines, required=()):
        params = {
            "message": "Tell me",
            "requestedSchema": {
                "type": "object",
                "properties": properties,
                "required": list(required),
            },
        }
        errors = io.StringIO()
        with (
            mock.patch.object(sys, "stdin", io.StringIO("".join(f"{line}\n" for line in lines))),
            contextlib.redirect_stderr(errors),
        ):
            result = terminal.answer_form(params)
        self.shown = errors.getvalue()
        return result

    def test_permission(self):
        for line, action in (("y", "accept"), ("YES", "accept"), ("n", "decline"), ("", "decline")):
            self.assertEqual(self.answer({}, line)["action"], action)
        self.assertEqual(self.answer({})["action"], "cancel")

    def test_fields(self):
        properties = {
            "size": {"type": "integer", "minimum": 1},
            "color": {"type": "string", "enum": ["red", "blue"], "title": "Colour"},
            "sure": {"type": "boolean", "description": "Are you sure?"},
            "note": {"type": "string"},
            "count": {"type": "integer", "default": 7},
            "kind": {"type": "string", "oneOf": [{"const": "a", "title": "A"}]},
        }
        result = self.answer(
            properties, "0", "x", "3", "", "Blue", "yes", "", "", "a", required=["size", "color"]
        )
        self.assertEqual(
            result["content"],
            {"size": 3, "color": "blue", "sure": True, "count": 7, "kind": "a"},
        )
        for text in ("Colour (red, blue): ", "Are you sure? (yes, no) [skip]: ", "count [7]: "):
            self.assertIn(text, self.shown)
        self.assertEqual(self.answer(properties, "3"), {"action": "cancel"})

    def test_pages(self):
        opened = mock.Mock(return_value=mock.Mock(returncode=0))

        def answer(url, line, found="/bin/open"):
            errors = io.StringIO()
            with (
                mock.patch.object(sys, "stdin", io.StringIO(line)),
                mock.patch("shutil.which", return_value=found),
                mock.patch("subprocess.run", opened),
                contextlib.redirect_stderr(errors),
            ):
                action = terminal.answer_url({"message": "Log in", "url": url})["action"]
            return action, errors.getvalue()

        page = "http://localhost/login"
        action, shown = answer(page, "y\n")
        self.assertEqual(action, "accept")
        self.assertIn(f"Log in\n{page}\n", shown)
        self.assertEqual(opened.call_args[0][0], ["/bin/open", page])
        opened.reset_mock()
        self.assertEqual(answer(page, "n\n")[0], "decline")
        self.assertEqual(answer(page, "")[0], "cancel")
        self.assertEqual(answer("intent:#Intent;end", "y\n")[0], "decline")
        opened.assert_not_called()
        action, shown = answer(page, "y\n", found=None)
        self.assertIn("Please open it yourself", shown)

    def test_playing_the_model(self):
        with (
            mock.patch.object(sys, "stdin", io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            answer = terminal.answer_sample(
                {"messages": [{"role": "user", "content": {"type": "text", "text": "Hi"}}]}
            )
        self.assertEqual(answer["content"]["text"], "")

    def test_colours(self):
        terminal_like = mock.Mock(isatty=lambda: True)
        with mock.patch.dict(os.environ):
            os.environ.pop("NO_COLOR", None)
            self.assertEqual(terminal.styled("x", "red", terminal_like), "\x1b[31mx\x1b[0m")
            self.assertEqual(terminal.styled("x", "red", io.StringIO()), "x")
            os.environ["NO_COLOR"] = "1"
            self.assertEqual(terminal.styled("x", "red", terminal_like), "x")


class Templates(CommandCase):
    """What ``hallway new`` creates has to work, or it teaches the wrong things."""

    def test_list(self):
        output = self.succeed("new")
        for name, text in scaffold.templates().items():
            self.assertIn(f"{name:<10}{text}", output)
            self.assertTrue(text.endswith("."))
        self.assertGreaterEqual(len(scaffold.templates()), 7)

    def test_each_one(self):
        folders = {os.path.join(self.home, n): 0 for n in ("plugins", "prompts", "connectors")}
        commands = {"prompts": "prompt", "connectors": "plug"}
        for template in scaffold.templates():
            with self.subTest(template):
                name = f"pocket_{template}"
                output = self.succeed("new", f"Pocket {template}", "-t", template, "--test")
                place = scaffold.place_of(template)
                folder = os.path.join(self.home, place)
                folders[folder] += 1
                path = os.path.join(folder, name + (".md" if place == "prompts" else ".py"))
                self.assertIn(path, output)
                with open(path, encoding="utf-8") as file:
                    self.assertNotIn("my_tool", file.read())
                command = commands.get(place, "emit" if template == "event" else "call")
                self.assertRegex(output, f"Try it:    hallway {command} (add_to_)?{name}")
                checked = self.succeed("check", name)
                shown = "pocket-resource://{day}" if template == "resource" else name
                self.assertIn(f"  {shown}", checked)
                self.assertNotIn("* ", checked)
        for folder, count in folders.items():
            done = subprocess.run(
                [sys.executable, "-m", "unittest", "discover", os.path.join(folder, "tests")],
                env={**os.environ, "PYTHONPATH": ROOT},
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertIn(f"Ran {2 * count} tests", done.stderr)

    def test_the_examples_at_their_top(self):
        for template, expected in (
            ("basic", "3\n"),
            ("sqlite", "Remembered as number 1.\n"),
            ("classes", "5 mi = 8.04672 km\n"),
            (
                "prompt",
                "Explain this text to a beginner, in at most five sentences:\n\n"
                "> The meeting is on Monday at nine\n",
            ),
        ):
            output = self.succeed("new", template, "-t", template)
            path = output.split("\n")[0].removeprefix("Created ")
            import shlex

            command = shlex.split(scaffold.example(path))
            self.assertEqual(command[0], "hallway")
            self.assertEqual(self.succeed(*command[1:]), expected)

    def test_names(self):
        for text, name in (("Word Count", "word_count"), ("a", "a"), ("Read-Note!", "read_note")):
            self.assertEqual(scaffold.plugin_name(text), name)
        for text in ("", "5a", "class", "é", "x" * 41):
            with self.subTest(text), self.assertRaises(scaffold.ScaffoldError):
                scaffold.plugin_name(text)

    def test_nothing_is_overwritten(self):
        self.succeed("new", "thing")
        self.fail_with("exists already", "new", "thing", "-t", "files", "--test")
        self.assertFalse(os.path.exists(os.path.join(self.plugins, "tests")))
        self.fail_with("unknown template 'poem'; there are: ask, basic", "new", "x", "-t", "poem")


class Serving(CommandCase):
    def command(self, *arguments):
        return [sys.executable, "-m", "hallway", "serve", *arguments]

    def environment(self):
        return {**os.environ, "PYTHONPATH": ROOT}

    def start(self, *arguments):
        """Run a server in the background."""
        process = subprocess.Popen(
            self.command(*arguments),
            env=self.environment(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )

        def stop():
            process.terminate()
            process.communicate(timeout=10)

        self.addCleanup(stop)
        return process

    def test_stdio(self):
        self.write("demo.py", "from hallway import tool\nprint('x')\n@tool\ndef hi(): print('y')")
        extra = os.path.join(self.tempdir(), "extra")
        os.mkdir(extra)
        with open(os.path.join(extra, "more.py"), "w", encoding="utf-8") as file:
            file.write("from hallway import tool\n@tool\ndef more(): pass")
        for protocol in ("modern", "2024-11-05"):
            with Client.stdio(
                self.command("--plugins", extra, "--no-builtin", "--log", "error"),
                env=self.environment(),
                protocol=protocol,
                timeout=20,
            ) as client:
                self.assertEqual([t["name"] for t in client.list_tools()], ["hi", "more"])
                self.assertFalse(client.call_tool("hi")["isError"])

    def test_socket_and_http(self):
        with contextlib.closing(__import__("socket").create_server(("127.0.0.1", 0))) as free:
            port = free.getsockname()[1]
        process = self.start("--socket", "--http", str(port))
        path = os.path.join(self.home, "server.sock")

        def connect(open_client):
            try:
                with open_client() as client:
                    return [t["name"] for t in client.list_tools()]
            except TransportError:
                return None

        found = []
        wait_until(lambda: found.append(connect(lambda: Client.unix(path))) or found[-1], 10)
        self.assertEqual(found[-1], ["calculate", "now"])
        url = f"http://127.0.0.1:{port}/mcp"
        token = Home().read_token()
        wait_until(lambda: connect(lambda: Client.http(url, token=token)), 10, "HTTP")
        with self.assertRaisesRegex(Exception, "401"):
            Client.http(url, token="wrong-token").connect()
        process.terminate()
        _, errors = process.communicate(timeout=10)
        self.assertEqual(process.returncode, 0)
        self.assertIn(f"serving {url} (the password is in", errors)
        self.assertNotIn(token, errors)

    def test_only_for_programs(self):
        """Somebody who types ``hallway serve`` should learn what to do instead."""
        code = """
import os, pty, sys
pid, fd = pty.fork()
if pid == 0:
    os.execv(sys.executable, [sys.executable, "-m", "hallway", "serve"])
text = b""
while b"hallway call" not in text:
    text += os.read(fd, 1000)
print("shown")
os.write(fd, b"\\x04")
try:
    while os.read(fd, 1000): pass
except OSError: pass
os.waitpid(pid, 0)
"""
        done = subprocess.run(
            python_command(code), env=self.environment(), capture_output=True, text=True, timeout=30
        )
        self.assertEqual(done.stdout.strip(), "shown", done.stderr)


if __name__ == "__main__":
    unittest.main()
