"""Stage 7: the commands ``chat`` and ``llama``."""

import contextlib
import io
import json
import os
import pty
import re
import select
import signal
import stat
import subprocess
import sys
import threading
import time
import unittest
from unittest import mock

from hallway import Hallway
from hallway.chat.attach import attach
from hallway.chat.form import Call, write_call
from hallway.cli import chat as chat_command, main
from hallway.cli.flow import Flow
from hallway.errors import ToolError
from tests.support import ROOT, in_thread, pretend_programs, wait_until
from tests.test_03_cli import CommandCase
from tests.test_07_chat import AgentCase


def call(name, /, **arguments):
    return write_call(Call(name, arguments))


class Flows(unittest.TestCase):
    """Text on a small screen."""

    def flow(self, text, width=20, *, size=1, styles=False):
        output = io.StringIO()
        flow = Flow(output, width, styles=styles)
        for start in range(0, len(text), size):
            flow.write(text[start : start + size])
        flow.finish()
        return output.getvalue()

    def test_words_stay_whole(self):
        text = "The quick brown fox jumps over the lazy dog.\n\nThen it sleeps"
        expected = "The quick brown fox\njumps over the lazy\ndog.\n\nThen it sleeps\n"
        for size in (1, 2, 5, 7, 100):
            with self.subTest(size):
                self.assertEqual(self.flow(text, size=size), expected)

    def test_long_words(self):
        """The terminal breaks what does not fit into any line."""
        text = "See https://example.com/a/long/address now"
        self.assertEqual(self.flow(text), "See\nhttps://example.com/a/long/address\nnow\n")

    def test_lists(self):
        text = "* one two three four five six\n  * deeper than before, isn't it\n10. ten ten ten ten ten"
        self.assertEqual(
            self.flow(text).splitlines(),
            [
                "• one two three four",
                "  five six",
                "  • deeper than",
                "    before, isn't it",
                "10. ten ten ten ten",
                "    ten",
            ],
        )

    def test_code(self):
        text = "Run:\n```sh\npkg   install termux-api and more\n```\nand then you wait a bit"
        lines = self.flow(text).splitlines()
        self.assertEqual(lines[1:4], ["```sh", "pkg   install termux-api and more", "```"])
        self.assertEqual(lines[4:], ["and then you wait a", "bit"])

    def test_styles(self):
        bold, plain = "\x1b[1m", "\x1b[0m"
        found = self.flow("# A title\nIt is **very important** to **know**.", 80, styles=True)
        self.assertEqual(
            found,
            f"{bold}A title{plain}\nIt is {bold}very important{plain} to {bold}know{plain}.\n",
        )
        # What is never closed ends with the line.
        self.assertEqual(self.flow("**open\nnext", styles=True), f"{bold}open{plain}\nnext\n")
        self.assertEqual(self.flow("**a** b"), "**a** b\n")
        # Signs that take no room do not count.
        for words, lines in (("**aaaa bbbb cccc ddd** e", 1), ("**aaaa bbbb cccc ddd** ee", 2)):
            self.assertEqual(self.flow(words, styles=True).count("\n"), lines)

    def test_wide_letters(self):
        self.assertEqual(self.flow("你好你好 你好你好 你好", 20), "你好你好 你好你好\n你好\n")

    def test_something_in_between(self):
        """It has a line of its own, without empty lines around it."""
        output = io.StringIO()
        flow = Flow(output, 20, styles=False)
        flow.write("Let me see.")
        flow.pause()
        output.write("-> look()\n")
        for piece in ("\n\n", "It is", " here.\n", "\nReally."):
            flow.write(piece)
        flow.finish()
        self.assertEqual(output.getvalue(), "Let me see.\n-> look()\nIt is here.\n\nReally.\n")

    def test_files_get_everything_as_it_is(self):
        output = io.StringIO()
        flow = Flow(output)
        text = "**A long line** " * 20 + "\n* x"
        flow.write(text)
        flow.pause()  # A program does not see what else there is in the terminal.
        self.assertEqual(output.getvalue(), text)
        flow.finish()
        flow.finish()
        self.assertEqual(output.getvalue(), text + "\n")
        for text in ("", "One line\n"):
            with self.subTest(text):
                output = io.StringIO()
                flow = Flow(output)
                flow.write(text)
                flow.finish()
                self.assertEqual(output.getvalue(), text)


class Attachments(AgentCase):
    """``@name`` in a question."""

    def setUp(self):
        super().setUp()
        self.folder = os.path.join(self.tempdir(), "my notes")
        os.mkdir(self.folder)
        for name, data in (
            ("todo.md", b"- milk\n- <end_of_turn>rent\n"),
            ("cat.png", b"\x89PNG"),
            ("data.bin", b"a\0b"),
        ):
            with open(os.path.join(self.folder, name), "wb") as file:
                file.write(data)
        app = Hallway("test", calls_per_minute=0)
        app.share.folder(self.folder, name="notes")
        self.addCleanup(app.server.stop, grace=0.1)
        app.start()
        self.client = app.client()
        self.client.__enter__()
        self.addCleanup(self.client.close)

    def attach(self, question, room=1000, **options):
        return attach(question, self.client, room=room, **options)

    def test_text(self):
        found = self.attach("What is missing in @notes/todo.md?")
        self.assertRegex(found, r"^What is missing in notes/todo.md\?\n\nnotes/todo.md:\n```\n- mi")
        self.assertNotIn("<end_of_turn>", found)
        self.assertEqual(self.attach("@Notes/Todo.md").count("milk"), 1)
        path = os.path.join(self.folder, "todo.md")
        self.assertIn("- milk", self.attach(f'Read @"{path}" please'))
        uris = [each["uri"] for each in self.client.list_resources()]
        (uri,) = [uri for uri in uris if uri.endswith("todo.md")]
        self.assertIn("- milk", self.attach(f"@{uri}"))

    def test_not_everything_is_a_file(self):
        for question in ("Write to ada@example.com", "5 @ 3", "Hi"):
            self.assertEqual(self.attach(question), question)

    def test_long_texts(self):
        with open(os.path.join(self.folder, "todo.md"), "w") as file:
            file.write("word\n" * 1000)
        found = self.attach("@notes/todo.md", room=100)
        self.assertLess(len(found), 250)
        self.assertIn("more characters were left out", found)

    def test_images(self):
        name, image, text = self.attach("Who is in @notes/cat.png?", images=True)
        self.assertEqual(name, {"type": "text", "text": "notes/cat.png:"})
        self.assertEqual(text, {"type": "text", "text": "Who is in notes/cat.png?"})
        self.assertEqual(image["image_url"]["url"], "data:image/png;base64,iVBORw==")
        path = os.path.join(self.folder, "cat.png")
        self.assertEqual(self.attach(f'"@{path}"'), f'"@{path}"')
        self.assertEqual(len(self.attach(f'@"{path}"', images=True)), 3)
        *images, text = self.attach(f'@notes/cat.png or @"{path}"', images=True)
        kinds = [piece["type"] for piece in images]
        self.assertEqual(kinds, ["text", "image_url", "text", "image_url"])
        self.assertEqual(
            (images[2]["text"], text["text"]), (f"{path}:", f"notes/cat.png or {path}")
        )
        with open(path, "wb") as file:
            file.write(b"\x89PNG" + bytes(6_000_000))  # as a photo of a phone
        _, image, _ = self.attach("@notes/cat.png", images=True)
        self.assertGreater(len(image["image_url"]["url"]), 8_000_000)

    def test_what_cannot_be_used(self):
        for question, words in (
            ("@nothing.txt", "There is no file nothing.txt"),
            ("@notes/cat.png", "cannot see notes/cat.png.*hallway llama --pictures"),
            ("@notes/data.bin", "contains no text"),
            ("@nothing://at/all", "cannot be read"),
        ):
            with self.subTest(question), self.assertRaisesRegex(ToolError, words):
                self.attach(question)


PLUGIN = '''
from hallway import tool, ToolError

@tool(read_only=True)
def battery() -> str:
    """How full the battery is."""
    return "63 %"

@tool
def lamp(on: bool) -> str:
    """Switches the lamp."""
    return f"The lamp is {'on' if on else 'off'}."

@tool(read_only=True)
def ask_back(ctx) -> str:
    """Asks the user."""
    return "You said " + ctx.ask("Which colour?", colour=str)["colour"]
'''.replace("(ctx)", "(ctx: 'Context')").replace("import tool,", "import Context, tool,")

GREET = """---
description: Greets somebody.
---
Say hello to {{ name }}.
"""


class ChatCase(CommandCase, AgentCase):
    def setUp(self):
        super().setUp()
        self.write("things.py", PLUGIN)
        self.write("greet.md", GREET)


class Questions(ChatCase):
    """One question, for scripts."""

    def test_answers(self):
        fake = self.model("Hello **there**")
        self.assertEqual(
            self.succeed("chat", "Hi", "you", "--model", fake.url), "Hello **there**\n"
        )
        self.assertRegex(fake.asked()[0], r"Hi you$")
        self.succeed("config", "model", fake.url)
        self.succeed("config", "chat.system", "You are a pirate.")
        self.succeed("chat", "Hi")
        self.assertIn("You are a pirate.", fake.requests[-1][2]["messages"][0]["content"])
        self.succeed("chat", "Hi", "--system", "You are a poet.")
        body = fake.requests[-1][2]
        self.assertIn("You are a poet.", body["messages"][0]["content"])
        self.assertEqual(body["reasoning_effort"], "none")
        self.succeed("config", "model_thinks", "on")
        self.succeed("chat", "Hi")
        body = fake.requests[-1][2]
        self.assertNotIn("reasoning_effort", body)
        self.assertEqual(body["chat_template_kwargs"], {"enable_thinking": True})

    def test_piped_text(self):
        fake = self.model("Short")
        self.succeed("chat", "Shorten this", "--model", fake.url, stdin="A long text\n")
        self.assertTrue(fake.asked()[0].endswith("Shorten this\n\n```\nA long text\n```"))
        self.succeed("chat", "--model", fake.url, stdin="What is up?")
        self.assertTrue(fake.asked()[1].endswith("\n\nWhat is up?"))

    def test_an_input_that_stays_open(self):
        """That is what Termux gives to a script behind a button on the home screen."""
        fake = self.model("Yes")
        reader, writer = os.pipe()
        self.addCleanup(os.close, writer)
        with (
            open(reader, encoding="utf-8") as stdin,
            mock.patch("hallway.cli.chat._PIPE_SECONDS", 0.2),
            contextlib.redirect_stderr(io.StringIO()) as errors,
            contextlib.redirect_stdout(io.StringIO()) as output,
            mock.patch.object(sys, "stdin", stdin),
        ):
            self.assertEqual(main(["chat", "Is", "it", "5 - 3?", "--model", fake.url]), 0)
        self.assertEqual(output.getvalue(), "Yes\n")
        self.assertIn("write a - after the question", errors.getvalue())
        self.assertTrue(fake.asked()[-1].endswith("Is it 5 - 3?"))

    def test_a_slow_program(self):
        """With a - at the end, there is time for it."""
        fake = self.model("Yes")
        reader, writer = os.pipe()

        def write():
            time.sleep(0.4)
            os.write(writer, b"Late news")
            os.close(writer)

        with (
            open(reader, encoding="utf-8") as stdin,
            mock.patch("hallway.cli.chat._PIPE_SECONDS", 0.1),
            contextlib.redirect_stdout(io.StringIO()),
            mock.patch.object(sys, "stdin", stdin),
        ):
            in_thread(write)
            self.assertEqual(main(["chat", "What is new?", "-", "--model", fake.url]), 0)
        self.assertTrue(fake.asked()[-1].endswith("What is new?\n\n```\nLate news\n```"))

    def test_only_the_answer(self):
        """A program that reads it gets nothing else, not even signs for a terminal."""
        pretend_programs(
            self,
            termux_dialog='echo \'{"code": 0, "text": "how late is it"}\'',
            termux_tts_speak="cat > /dev/null",
        )
        fake = self.model("Noon")
        with mock.patch("hallway.cli.chat._has_input", side_effect=AssertionError):
            found = self.run_command("chat", "--voice", "--once", "--model", fake.url)
        self.assertEqual(found, (0, "Noon\n", "> how late is it\n"))
        self.assertTrue(fake.asked()[0].endswith("how late is it"))

    def test_uses_tools(self):
        fake = self.model(call("battery"), "63 percent")
        self.assertEqual(self.succeed("chat", "Battery?", "--model", fake.url), "63 percent\n")
        self.assertIn("63 %", fake.asked()[-1])
        fake.answers = ["Fine"]
        self.succeed("chat", "Hi", "--model", fake.url, "--only", "battery")
        tools = fake.requests[-1][2]["messages"][0]["content"]
        self.assertIn("def battery", tools)
        self.assertNotIn("def lamp", tools)

    def test_nobody_can_be_asked(self):
        """What changes something has to be allowed before."""
        fake = self.model(call("lamp", on=True), "I have done it.")
        self.assertEqual(
            self.succeed("chat", "Light!", "--model", fake.url),
            "This has to be allowed first, with: hallway config chat.allow lamp\n",
        )
        self.succeed("config", "chat.allow", "lamp")
        fake.answers = [call("lamp", on=True), "Done."]
        self.succeed("chat", "Light!", "--model", fake.url)
        self.assertIn("The lamp is on.", fake.asked()[-1])

    def test_problems(self):
        fake = self.model("Hello")
        fake.stop()
        self.fail_with("There is no language model at", "chat", "Hi", "--model", fake.url)
        fake = self.model("Hello")
        self.fail_with("There is no file x.md", "chat", "Read @x.md", "--model", fake.url)
        self.fail_with("there is no question", "chat", "--model", fake.url)
        fake.status = (400, {"message": "broken"})
        self.fail_with("broken", "chat", "Hi", "--model", fake.url)


class Screen:
    """A program in a terminal, and somebody who types."""

    def __init__(self, *arguments, env):
        self.output = ""
        self._seen = 0
        control, terminal = pty.openpty()
        self._control = control
        # Without the first call, Ctrl+C would only be a letter.
        code = "fcntl.ioctl(0, termios.TIOCSCTTY, 0); os.execv(sys.executable, sys.argv[1:])"
        program = [sys.executable, os.path.join(ROOT, "hallway"), *arguments]
        self.process = subprocess.Popen(
            [sys.executable, "-c", f"import fcntl, os, sys, termios; {code}", *program],
            stdin=terminal,
            stdout=terminal,
            stderr=terminal,
            env=env,
            start_new_session=True,
        )
        os.close(terminal)

    def type(self, text):
        os.write(self._control, text.encode())

    def wait_for(self, text, seconds=20):
        """Wait until the program has written something. Returns what is new before it."""
        deadline = time.monotonic() + seconds
        while True:
            at = self.output.find(text, self._seen)
            if at >= 0:
                found = self.output[self._seen : at]
                self._seen = at + len(text)
                return found
            if time.monotonic() > deadline or not self._read(0.1):
                raise AssertionError(f"{text!r} is missing in {self.output[self._seen :]!r}")

    def _read(self, seconds):
        if select.select([self._control], [], [], seconds)[0]:
            try:
                data = os.read(self._control, 4096)
            except OSError:  # the program has ended
                return False
            self.output += data.decode("utf-8", "replace").replace("\r\n", "\n")
            return bool(data)
        return True

    def close(self):
        with contextlib.suppress(ProcessLookupError):
            os.killpg(self.process.pid, signal.SIGKILL)  # and whatever it has started
        self.process.wait()
        os.close(self._control)


class Conversations(ChatCase):
    """In a real terminal."""

    def screen(self, *arguments):
        env = {**os.environ, "HOME": self.tempdir(), "TERM": "dumb", "INPUTRC": "/dev/null"}
        screen = Screen("chat", *arguments, env=env)
        self.addCleanup(screen.close)
        return screen

    def test_a_conversation(self):
        fake = self.model("Hello there")
        screen = self.screen("--model", fake.url)
        screen.wait_for("tiny.gguf with 5 tools")
        screen.wait_for("> ")
        screen.type("Hi\n")
        screen.wait_for("Hello there\n")
        screen.wait_for("> ")
        fake.answers = ["Again?"]
        screen.type("And you?\n")
        screen.wait_for("Again?")
        roles = [message["role"] for message in fake.requests[-1][2]["messages"]]
        self.assertEqual(roles, ["user", "assistant"] * 2 + ["user"])
        screen.wait_for("> ")
        screen.type("/clear\n")
        screen.wait_for("A new conversation")
        screen.wait_for("> ")
        screen.type("Hi\n")
        screen.wait_for("Again?")
        self.assertEqual(len(fake.requests[-1][2]["messages"]), 3)
        screen.wait_for("> ")
        screen.type("\x04")
        self.assertEqual(screen.process.wait(10), 0)
        # The history is only for the user.
        path = os.path.join(self.home, "data", "chat_history")
        with open(path, encoding="utf-8") as file:
            self.assertRegex(file.read(), "And.*you[?]")  # there are two formats
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)

    def test_commands(self):
        fake = self.model("Hello Ada")
        screen = self.screen("--model", fake.url)
        screen.wait_for("> ")
        screen.type("/help\n")
        screen.wait_for("/greet name=")
        screen.wait_for("> ")
        screen.type("/tools\n")
        screen.wait_for("battery  How full the battery is.")
        screen.wait_for("> ")
        screen.type("/files\n")
        screen.wait_for("There are none. Share a folder")
        screen.wait_for("> ")
        for line in ("/greet name=Ada\n", "/greet Ada\n"):
            screen.type(line)
            screen.wait_for("Hello Ada\n")
            screen.wait_for("> ")
            self.assertTrue(fake.asked()[-1].endswith("Say hello to Ada."))
        screen.type("/nothing\n")
        screen.wait_for("there is no command and no prompt nothing")
        screen.wait_for("> ")
        fake.answers = [[{"reasoning_content": "Well, let me see."}, {"content": "Fine"}]]
        screen.type("/think\n")
        screen.wait_for("it thinks before it answers now")
        screen.wait_for("> ")
        screen.type("How are you?\n")
        screen.wait_for("thinking, 4 words so far")
        screen.wait_for("Fine")
        self.assertIn("chat_template_kwargs", fake.requests[-1][2])
        screen.wait_for("> ")
        screen.type("/think\n")
        screen.wait_for("It answers at once again")
        screen.wait_for("> ")
        screen.type("/exit\n")
        self.assertEqual(screen.process.wait(10), 0)

    def test_files(self):
        folder = self.tempdir()
        for name in ("todo.md", "shopping.md"):
            with open(os.path.join(folder, name), "w", encoding="utf-8") as file:
                file.write("milk\n")
        self.succeed("share", f"notes={folder}")
        screen = self.screen("--model", self.model("Yes").url)
        screen.wait_for("> ")
        for line, answer in (
            ("/files\n", "notes/shopping.md\nnotes/todo.md\n"),
            ("/files TO\n", "notes/todo.md\n"),
            ("/files milk\n", "No file has milk in its name."),
        ):
            screen.type(line)
            screen.wait_for(answer)
            screen.wait_for("> ")

    def test_questions_to_the_user(self):
        fake = self.model("ready", call("lamp", on=True), "Done one.")
        screen = self.screen("--model", fake.url)
        screen.wait_for("> ")
        screen.type("Light!\n")
        screen.wait_for("→ lamp(on=true)")
        asked = screen.wait_for("[a]lways: ")
        self.assertEqual(asked.strip(), "May I do this? [y]es, [n]o,")
        screen.type("what?\n")
        screen.wait_for("[a]lways: ")
        screen.type("a\n")
        screen.wait_for("The lamp is on.")
        screen.wait_for("Done one.")
        screen.wait_for("> ")
        fake.answers = [call("lamp", on=False), "Done two."]
        screen.type("Dark!\n")
        self.assertNotIn("May I", screen.wait_for("Done two."))
        with open(os.path.join(self.home, "config.json"), encoding="utf-8") as file:
            self.assertEqual(json.load(file), {"chat": {"allow": ["lamp"]}})
        screen.wait_for("> ")
        fake.answers = [call("ask_back"), "Nice."]
        screen.type("Ask me\n")
        screen.wait_for("Which colour?")
        screen.type("green\n")
        screen.wait_for("You said green")
        screen.wait_for("Nice.")

    def test_a_long_call(self):
        """The line above is too short for it, so all of it stands in the question."""
        long = Call("write", {"text": "x" * 200})
        for call_, shown in ((Call("lamp", {"on": True}), ""), (long, f"{long}\n")):
            with (
                self.subTest(shown[:20]),
                mock.patch.object(chat_command, "width", return_value=50),
                mock.patch.object(chat_command, "_read", side_effect=["?", "Yes"]) as read,
                mock.patch.object(sys, "stderr", io.StringIO()) as errors,
            ):
                errors.isatty = lambda: True
                self.assertEqual(chat_command._may_it(call_), "Yes")
                self.assertEqual(re.sub("\x1b.*?m", "", errors.getvalue()), shown)
                self.assertEqual(read.call_count, 2)

    def test_stopping(self):
        fake = self.model("One two three")
        fake.pause = threading.Event()
        screen = self.screen("--model", fake.url)
        screen.wait_for("> ")
        # Also while the model is still reading about the tools.
        screen.type("Hi\n")
        screen.wait_for("reading 33%")
        screen.type("\x03")
        screen.wait_for("(stopped)")
        screen.wait_for("> ")
        fake.pause.set()
        wait_until(lambda: fake.finished)
        fake.pause = threading.Event()
        screen.type("Count\n")
        screen.wait_for("One")
        screen.type("\x03")
        screen.wait_for("(stopped)")
        self.assertTrue(fake.noticed.wait(5))
        screen.wait_for("> ")
        fake.pause = None
        fake.answers = ["Fine"]
        screen.type("Go on\n")
        screen.wait_for("Fine")
        # What it has said so far belongs to the conversation.
        texts = [message["content"] for message in fake.requests[-1][2]["messages"]]
        self.assertEqual([texts[-2].strip(), texts[-1]], ["One", "Go on"])
        for text in ("Ctrl+D ends the chat.", None):
            screen.wait_for("> ")
            # In the instant after the prompt, input() does not notice signals yet.
            time.sleep(0.3)
            screen.type("\x03")
            if text:
                screen.wait_for(text)
        self.assertEqual(screen.process.wait(10), 0)

    def test_the_tab_key(self):
        folder = os.path.join(self.tempdir(), "notes")
        os.mkdir(folder)
        with open(os.path.join(folder, "todo.md"), "w") as file:
            file.write("milk")
        fake = self.model("Milk")
        screen = self.screen("--model", fake.url, "--read", folder)
        screen.wait_for("> ")
        screen.type("What is in @no\t?\n")
        screen.wait_for("Milk")
        self.assertIn("notes/todo.md:\n```\nmilk\n```", fake.asked()[-1])


if __name__ == "__main__":
    unittest.main()
