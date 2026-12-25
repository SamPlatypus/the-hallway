"""Stage 7: starting llama.cpp, and keeping what the model has read."""

import contextlib
import json
import os
import socket
import stat
import struct
import sys
import time
import unittest
from unittest import mock

from hallway import tool
from hallway.chat import kept, llama
from hallway.chat.gguf import ModelFile, find_models
from hallway.chat.kept import Kept
from hallway.device.model import LocalModel
from hallway.errors import HallwayError, ToolError
from hallway.home import Home

from .support import ROOT, ServerCase
from .test_07_chat import AgentCase
from .test_07_cli import ChatCase, Screen

GEMMA = "{{ bos_token }}<start_of_turn>user\n{{ message['content'] }}"
TEXT, LIST = 8, 9


def _text(value):
    data = value.encode()
    return struct.pack("<Q", len(data)) + data


def write_model(path, facts=None, *, template=GEMMA, architecture="gemma3", context=32768):
    """A file that begins like the one of a model. The rest is missing."""
    values = [
        ("general.architecture", TEXT, _text(architecture)),
        ("general.size", 10, struct.pack("<Q", 5)),
        (
            "tokenizer.tokens",
            LIST,
            struct.pack("<IQ", TEXT, 3) + _text("a") + _text("") + _text("ü"),
        ),
        ("tokenizer.scores", LIST, struct.pack("<IQ3f", 6, 3, 1, 2, 3)),
        ("nested", LIST, struct.pack("<IQ", LIST, 1) + struct.pack("<IQ2b", 1, 2, 1, 2)),
        ("tokenizer.chat_template", TEXT, _text(template)),
        (f"{architecture}.context_length", 4, struct.pack("<I", context)),
        *(facts or ()),
    ]
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as file:
        file.write(b"GGUF" + struct.pack("<IQQ", 3, 0, len(values)))
        for key, kind, data in values:
            file.write(_text(key) + struct.pack("<I", kind) + data)
        file.write(b"\0" * 100)
    return path


class ModelFiles(ServerCase):
    def path(self, name="tiny.gguf"):
        return os.path.join(self.tempdir(), name)

    def test_facts(self):
        model = ModelFile(write_model(self.path("Tiny-Q8.gguf")))
        self.assertEqual(model.name, "Tiny-Q8.gguf")
        self.assertEqual((model.architecture, model.context), ("gemma3", 32768))
        self.assertEqual(model.template, GEMMA)
        self.assertEqual(model.size, os.path.getsize(model.path))

    def test_who_needs_our_template(self):
        for template, wanted in (
            (GEMMA, True),
            (GEMMA + "{% if tools %}", False),  # somebody has improved it
            ("<|turn>user\n", False),  # another family
            ("", False),
        ):
            with self.subTest(template):
                model = ModelFile(write_model(self.path(), template=template))
                self.assertEqual(model.leaves_tools_out, wanted)

    def test_other_files(self):
        path = self.path()
        with self.assertRaisesRegex(ToolError, "cannot be read"):
            ModelFile(path)
        write_model(path)
        with open(path, "rb") as file:
            whole = file.read()
        for data, words in (
            (b"PK\3\4" + b"\0" * 50, "not a GGUF file"),
            (b"", "cannot be read"),
            (whole[:200], "cannot be read"),
            (whole[:4] + struct.pack("<I", 1) + whole[8:], "version 1"),
        ):
            with self.subTest(words), open(path, "wb") as file:
                file.write(data)
                file.flush()
                with self.assertRaisesRegex(ToolError, words):
                    ModelFile(path)
        write_model(path, [("strange", 77, b"")], template="", architecture="x")
        # Everything that matters came before it.
        self.assertEqual(ModelFile(path).context, 32768)

    def test_finding_them(self):
        home = self.tempdir()
        hub = f"{home}/.cache/huggingface/hub/models--a--b/snapshots/123"
        wanted = [
            f"{home}/models/one.gguf",
            f"{home}/models/more/two.GGUF",
            f"{home}/models/big-00001-of-00002.gguf",
            f"{home}/three.gguf",
            f"{hub}/four.gguf",
        ]
        for path in (
            *wanted,
            f"{home}/models/mmproj-one.gguf",
            f"{home}/models/big-00002-of-00002.gguf",
            f"{home}/models/readme.txt",
            f"{home}/elsewhere/five.gguf",
        ):
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w"):
                pass
        os.symlink(wanted[0], f"{home}/same.gguf")
        with (
            mock.patch.dict(os.environ, {"HOME": home}),
            contextlib.chdir(home) if hasattr(contextlib, "chdir") else _chdir(home),
        ):
            found = find_models()
        names = [os.path.basename(path) for path in found]
        self.assertEqual(
            sorted(names)[:4], ["big-00001-of-00002.gguf", "four.gguf", "same.gguf", "three.gguf"]
        )
        self.assertEqual(len(names), 5)  # the link and its target are the same


@contextlib.contextmanager
def _chdir(folder):
    """Python 3.10 has no contextlib.chdir."""
    before = os.getcwd()
    os.chdir(folder)
    try:
        yield
    finally:
        os.chdir(before)


class Commands(ServerCase):
    """How llama-server is started."""

    def setUp(self):
        super().setUp()
        self.home = Home(self.tempdir())
        self.home.read_model_key()
        self.model = ModelFile(write_model(os.path.join(self.tempdir(), "tiny.gguf")))
        #: As if this version knew all of them.
        self.known = {
            *("--model", "--port", "--ctx-size", "--parallel", "--ctx-checkpoints"),
            *("--cache-ram", "--slot-save-path", "--threads", "--chat-template-file"),
            *("--mcp-servers-config", "--api-key-file"),
        }

    def command(self, **options):
        options = {"port": 8080, "known": self.known, **options}
        found = llama.command("llama-server", self.model, self.home, **options)
        self.assertEqual(found[0], "llama-server")
        more = options.get("more", ())
        words = found[1 : len(found) - len(more)]
        self.assertEqual(found[len(found) - len(more) :], [*more])
        return dict(zip(words[::2], words[1::2], strict=True))

    def test_for_a_phone(self):
        with mock.patch.object(llama, "fast_cores", return_value=(4, 5, 6, 7)):
            options = self.command()
        self.assertEqual(options["--model"], self.model.path)
        self.assertEqual(options["--parallel"], "1")
        self.assertEqual(options["--ctx-size"], "8192")
        self.assertEqual(options["--threads"], "4")
        self.assertTrue(os.path.isfile(options["--chat-template-file"]))
        self.assertEqual(options["--api-key-file"], self.home.model_key)
        with mock.patch.object(llama, "fast_cores", return_value=()):
            self.assertNotIn("--threads", self.command(more=["--mmproj", "x"]))

    def test_room(self):
        self.assertEqual(self.command(context=20000)["--ctx-size"], "20000")
        self.model.context = 2048
        self.assertEqual(self.command()["--ctx-size"], "2048")
        self.model.context = 0
        self.assertEqual(self.command()["--ctx-size"], "8192")

    def test_the_tools(self):
        path = self.command()["--mcp-servers-config"]
        with open(path, encoding="utf-8") as file:
            found = json.load(file)
        ours = dict(found["mcpServers"]["hallway"])
        self.assertEqual(ours["args"][1:], ["connect", "--home", self.home.path])
        # Servers that somebody has added stay there.
        found["mcpServers"]["other"] = {"command": "x"}
        found["mcpServers"]["hallway"]["command"] = "/old/python"
        with open(path, "w", encoding="utf-8") as file:
            json.dump(found, file)
        self.command()
        with open(path, encoding="utf-8") as file:
            found = json.load(file)["mcpServers"]
        self.assertEqual(found, {"other": {"command": "x"}, "hallway": ours})
        options = self.command(tools=False)
        self.assertNotIn("--mcp-servers-config", options)
        self.assertNotIn("--api-key-file", options)

    def test_other_versions_and_models(self):
        self.model.template = "{{ tools }}"
        self.assertNotIn("--chat-template-file", self.command())
        options = self.command(known={"--model", "--port", "--ctx-size"})
        self.assertEqual([*options], ["--model", "--port", "--ctx-size"])

    def test_what_a_version_knows(self):
        path = os.path.join(self.tempdir(), "llama-server")
        with open(path, "w", encoding="utf-8") as file:
            file.write(
                f"#!{sys.executable}\nprint('-m,   --model FNAME    a model, not-an--option')\n"
                "print('--ui, --no-ui   see --slot-save-path')\n"
            )
        os.chmod(path, 0o700)
        found = llama.known_options(path)
        self.assertEqual(found, {"--model", "--ui", "--no-ui", "--slot-save-path"})
        with self.assertRaisesRegex(HallwayError, "does not run"):
            llama.known_options("/does/not/exist")
        with (
            mock.patch.dict(os.environ, {"PATH": "/does/not/exist"}),
            self.assertRaisesRegex(HallwayError, "pkg install llama-cpp"),
        ):
            llama.find_program()


@tool
def echo(text: str) -> str:
    """Says the same."""
    return text


def extras(*sizes, first=3):
    """What llama-server writes behind the state: others, which begin with the token ``first``."""
    data = b"SCKP" + struct.pack("<II", 1, len(sizes))
    for size in sizes:
        data += struct.pack("<qii", 5, first, 5) + struct.pack("<Q", size) + b"x" * size
        data += struct.pack("<QQ", 0, 0)
    return data


class Keeping(AgentCase):
    """What the model has read about the tools."""

    def setUp(self):
        super().setUp()
        self.folder = self.tempdir()
        self.fake = self.model("Hello")
        self.files = {}
        self.fake.pages.update(
            {
                "/apply-template": lambda body: (200, {"prompt": self.render(body)}),
                "/slots/0?action=save": lambda body: self.save(body["filename"]),
                "/slots/0?action=restore": lambda body: self.restore(body["filename"]),
            }
        )

    @staticmethod
    def render(body):
        return "".join(f"<{m['role']}>{m['content']}\n" for m in body["messages"])

    def save(self, name):
        with open(os.path.join(self.folder, name), "wb") as file:
            file.write(b"SCKP the state" + extras(10, 300))
        return 200, {"n_saved": 100}

    def restore(self, name):
        if os.path.exists(os.path.join(self.folder, name)):
            return 200, {"n_restored": 100}
        return 400, {"error": {"message": "Unable to restore slot"}}

    def kept(self):
        return Kept(LocalModel(self.fake.url), self.folder)

    def paths(self):
        return [path for path, _, _ in self.fake.requests]

    def prepare(self, agent):
        self.fake.requests.clear()
        with mock.patch("hallway.chat.agent.WORTH_SECONDS", 0):
            return list(agent.prepare(kept=self.kept()))

    def test_only_once(self):
        steps = self.prepare(self.agent(self.fake, echo))
        self.assertEqual((steps[0].done, steps[0].total), (3, 9))
        read = [body for path, _, body in self.fake.requests if path == "/completion"]
        self.assertEqual(len(read), 1)
        self.assertEqual(read[0]["n_predict"], 0)
        # It ends where a conversation begins, and contains neither files nor the date.
        self.assertRegex(read[0]["prompt"], "<assistant>OK.\n<user>$")
        self.assertIn("def echo", read[0]["prompt"])
        self.assertNotIn(time.strftime("%Y"), read[0]["prompt"])
        self.assertEqual(self.paths()[-2:], ["/slots/0?action=save", "/v1/chat/completions"])
        # After the next start of llama-server, it remembers.
        self.prepare(self.agent(self.fake, echo))
        self.assertNotIn("/completion", self.paths())
        self.assertEqual(self.paths()[-2:], ["/slots/0?action=restore", "/v1/chat/completions"])

    def test_not_worth_it(self):
        self.fake.requests.clear()
        list(self.agent(self.fake).prepare(kept=self.kept()))
        self.assertIn("/completion", self.paths())
        self.assertNotIn("/slots/0?action=save", self.paths())

    def test_other_servers(self):
        """Which know nothing of all this."""
        del self.fake.pages["/slots/0?action=save"], self.fake.pages["/slots/0?action=restore"]
        self.fake.pages["/slots/0?action=save"] = (501, {"error": {"message": "not supported"}})
        self.fake.pages["/slots/0?action=restore"] = (501, {"error": {"message": "no"}})
        self.prepare(self.agent(self.fake))
        self.assertEqual(self.paths()[-1], "/v1/chat/completions")
        self.fake.pages["/apply-template"] = (404, {})
        self.prepare(self.agent(self.fake))
        self.assertEqual(self.paths(), ["/apply-template", "/v1/chat/completions"])

    def test_no_more_than_needed(self):
        found = self.kept()
        self.assertFalse(found.recall("some tools"))
        self.assertTrue(found.keep("some tools"))
        self.assertTrue(found.recall("some tools"))
        self.assertFalse(found.recall("other tools"))
        (name,) = os.listdir(self.folder)
        path = os.path.join(self.folder, name)
        with open(path, "rb") as file:
            self.assertEqual(file.read(), b"SCKP the state")
        # What the model has read is shorter than its window. Then the last state has to stay.
        with open(path, "wb") as file:
            file.write(b"SCKP the state" + extras(500, 20, 30, first=0))
        kept._shorten(path)
        with open(path, "rb") as file:
            self.assertEqual(file.read(), b"SCKP the state" + extras(30, first=0))
        kept._shorten(path)  # which changes nothing
        with open(path, "rb") as file:
            self.assertEqual(file.read(), b"SCKP the state" + extras(30, first=0))
        # Another format is left alone.
        for data in (b"state", b"state SCKP\1\0\0\0", extras(5)[:-1], b"s" + extras(5) + b"!"):
            with open(path, "wb") as file:
                file.write(data)
            with contextlib.suppress(struct.error):
                kept._shorten(path)
            with open(path, "rb") as file:
                self.assertEqual(file.read(), data)

    def test_somebody_else(self):
        """The model has forgotten the tools, and remembers them from the file."""
        task = 5
        self.fake.pages["/slots"] = lambda _: (200, [{"id": 0, "id_task": task}, {"id": 1}])
        agent = self.agent(self.fake, echo)
        self.prepare(agent)
        for number, wanted in ((5, []), (6, ["/slots/0?action=restore"]), (6, [])):
            task = number
            self.fake.requests.clear()
            agent.ask("Hi")
            self.assertEqual(self.paths(), [*wanted, "/v1/chat/completions"])
        # Nobody knows what happened after a question that was not answered.
        self.fake.status = (500, {"message": "oh"})
        with self.assertRaises(ToolError):
            agent.ask("Hi")
        self.fake.status = None
        task = 7
        self.fake.requests.clear()
        agent.ask("Hi")
        self.assertEqual(self.paths(), ["/v1/chat/completions"])
        # Other servers do not tell. Then it makes no difference either.
        for page in ((404, {}), (200, {}), (200, []), (200, [{"id": 0}]), (200, [5])):
            self.fake.pages["/slots"] = page
            agent.ask("Hi")
            self.fake.requests.clear()
            agent.ask("Hi")
            self.assertEqual(self.paths(), ["/v1/chat/completions"])

    def test_old_ones_are_deleted(self):
        found = self.kept()
        for number in range(4):
            found.keep(f"tools {number}")
            time.sleep(0.02)
        self.assertEqual(len(os.listdir(self.folder)), 2)
        self.assertTrue(found.recall("tools 2"))
        self.assertTrue(found.recall("tools 3"))

    def test_other_models(self):
        """The same text means something else to them."""
        found = self.kept()
        found.keep("tools")
        before = self.fake.pages["/props"]
        for name, value in (("build_info", "b2"), ("model_path", "/other.gguf")):
            self.fake.pages["/props"] = (200, {**before[1], name: value})
            self.assertFalse(found.recall("tools"))
        self.fake.pages["/props"] = before
        self.assertTrue(found.recall("tools"))


PROGRAM = """#!{python}
import sys
sys.path.insert(0, {root!r})
if "--help" in sys.argv:
    print("--model --port --ctx-size --mcp-servers-config --api-key-file --slot-save-path")
    sys.exit()
print("loading", *sys.argv[1:], flush=True)
{more}
import time
from tests.test_05_chains import FakeModel
fake = FakeModel(int(sys.argv[sys.argv.index("--port") + 1]))
fake.pages["/props"] = (200, {{
    "model_path": "tiny.gguf",
    "default_generation_settings": {{"n_ctx": 8192}},
    "chat_template_caps": {{"supports_tools": True}},
}})
while True:
    time.sleep(1)
"""


def free_port():
    with socket.create_server(("127.0.0.1", 0)) as server:
        return server.getsockname()[1]


class Llama(ChatCase):
    """``hallway llama``, with a program that only pretends to be llama-server."""

    def setUp(self):
        super().setUp()
        self.phone = self.tempdir()
        self.programs = self.tempdir()
        self.port = free_port()
        self.install()
        patch = mock.patch.dict(
            os.environ,
            {"HOME": self.phone, "PATH": self.programs, "NO_COLOR": "1"},
        )
        patch.start()
        self.addCleanup(patch.stop)

    def install(self, more=""):
        path = os.path.join(self.programs, "llama-server")
        with open(path, "w", encoding="utf-8") as file:
            file.write(PROGRAM.format(python=sys.executable, root=ROOT, more=more))
        os.chmod(path, 0o700)

    def model_file(self, name="tiny.gguf", **options):
        return write_model(os.path.join(self.phone, "models", name), **options)

    def screen(self, *arguments):
        env = {**os.environ, "TERM": "dumb", "INPUTRC": "/dev/null"}
        screen = Screen("llama", *arguments, "--port", str(self.port), env=env)
        self.addCleanup(screen.close)
        return screen

    def assertEnded(self):
        with self.assertRaises(OSError):
            socket.create_connection(("127.0.0.1", self.port), 1).close()

    def test_which_model(self):
        self.assertIn("llama download -hf", self.fail_quietly("llama"))
        first = self.model_file("Gemma-4B-Q8.gguf")
        self.assertIn(first, self.succeed("llama", "--print"))
        second = self.model_file("Gemma-1B-Q8.gguf")
        text = self.fail_quietly("llama", "--print")
        self.assertIn("There are several models", text)
        self.assertIn("Gemma-1B-Q8.gguf  0.0 GB", text)
        self.assertIn(second, self.succeed("llama", "1b", "--print"))
        self.assertIn(first, self.succeed("llama", first, "--print"))
        self.fail_with("there is no model 27b", "llama", "27b", "--print")

    def fail_quietly(self, *arguments):
        code, output, _ = self.run_command(*arguments)
        self.assertEqual(code, 1)
        return output

    def test_options(self):
        self.model_file()
        text = self.succeed("llama", "--print", "--context", "4096", "--", "--threads", "3")
        self.assertIn("--ctx-size 4096", text)
        self.assertRegex(text, "--threads 3$")
        self.assertIn("--port 8080", text)
        self.succeed("config", "model", "http://localhost:8123")
        self.assertIn("--port 8123", self.succeed("llama", "--print"))
        self.succeed("config", "model", "http://192.168.1.5:9000")
        self.assertIn("--port 8080", self.succeed("llama", "--print"))
        os.unlink(os.path.join(self.programs, "llama-server"))
        self.fail_with("pkg install llama-cpp", "llama", "--print")

    def test_running(self):
        self.model_file("one.gguf")
        self.model_file("two.gguf")
        screen = self.screen("two")
        screen.wait_for("two.gguf is ready, with room for 8192 tokens.")
        key = Home().read_model_key()
        screen.wait_for(f"It asks for this key once: {key}")
        self.fail_with("already a language model", "llama", "two", "--port", str(self.port))
        screen.type("\x03")
        self.assertEqual(screen.process.wait(10), 0)
        self.assertEnded()
        self.assertEqual(stat.S_IMODE(os.stat(Home().model_key).st_mode), 0o600)
        # The next time, it need not be named.
        self.assertIn("two.gguf", self.succeed("llama", "--print"))

    def test_with_the_chat(self):
        self.model_file()
        screen = self.screen("--chat")
        screen.wait_for("tiny.gguf with 5 tools")
        screen.wait_for("> ")
        screen.type("Hi\n")
        screen.wait_for("Hello")
        screen.wait_for("> ")
        screen.type("\x04")
        self.assertEqual(screen.process.wait(10), 0)
        self.assertEnded()

    def test_problems(self):
        self.model_file()
        port = str(self.port)
        self.install("sys.exit('unknown model architecture')")
        self.fail_with("unknown model architecture", "llama", "--port", port)
        self.install("import os, signal; os.kill(os.getpid(), signal.SIGKILL)")
        self.fail_with("too much memory", "llama", "--port", port)
        path = os.path.join(self.phone, "models", "tiny.gguf")
        with (
            mock.patch("hallway.device.facts.memory", return_value={"total": 1 << 30}),
            open(path, "rb"),
        ):
            self.fail_with("Android may end it", "llama", "--port", port)


if __name__ == "__main__":
    unittest.main()
