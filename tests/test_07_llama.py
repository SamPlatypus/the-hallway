"""Stage 7: starting llama.cpp, and keeping what the model has read."""

import contextlib
import json
import os
import re
import signal
import socket
import stat
import struct
import subprocess
import sys
import time
import unittest
from unittest import mock

from hallway import Hallway, tool
from hallway.chat import Kept, kept, llama
from hallway.chat.gguf import ModelFile, find_models, size_of
from hallway.cli import llama as llama_command
from hallway.device.model import LocalModel
from hallway.errors import HallwayError, ToolError
from hallway.home import Home
from hallway.server.signals import Bell

from .support import ROOT, ServerCase, free_port, python_command
from .test_07_chat import AgentCase
from .test_07_cli import ChatCase, Screen

GEMMA = "{{ bos_token }}<start_of_turn>user\n{{ message['content'] }}"
TEXT, LIST = 8, 9


def _text(value):
    data = value.encode()
    return struct.pack("<Q", len(data)) + data


def write_model(
    path, facts=None, *, template=GEMMA, architecture="gemma3", context=32768, parts=()
):
    """A file that begins like the one of a model. The rest is missing.

    ``parts`` are names, and where they begin behind the list of all of them.
    """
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
        file.write(b"GGUF" + struct.pack("<IQQ", 3, len(parts), len(values)))
        for key, kind, data in values:
            file.write(_text(key) + struct.pack("<I", kind) + data)
        for name, place in parts:
            file.write(_text(name) + struct.pack("<IQQIQ", 2, 8, 4, 0, place))
        file.write(b"\0" * (-file.tell() % 32 + 1000))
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

    def test_memory(self):
        def model(**numbers):
            facts = [
                (f"gemma3.{name.replace('__', '.')}", 4, struct.pack("<I", value))
                for name, value in numbers.items()
            ]
            return ModelFile(write_model(self.path(), facts))

        gemma = {"block_count": 34, "embedding_length": 2560, "attention__head_count": 8}
        gemma["attention__head_count_kv"] = 4
        size = {"attention__key_length": 256, "attention__value_length": 256}
        self.assertEqual(model(**gemma, **size).token_bytes, 34 * 4 * 512 * 2)
        shared = {"attention__shared_kv_layers": 20}
        self.assertEqual(model(**gemma, **size, **shared).token_bytes, 14 * 4 * 512 * 2)
        # Most models do not say how large a head is.
        self.assertEqual(model(**gemma).token_bytes, 34 * 4 * 640 * 2)
        self.assertEqual(model(block_count=34).token_bytes, 0)

    def test_a_table_that_stays_in_the_file(self):
        """Half of Gemma 4 E2B need not be in memory, so it fits on smaller phones."""
        name = "per_layer_token_embd.weight"
        for parts, size in (
            ([("a", 0), (name, 160), ("b", 800)], 640),
            ([("b", 800), (name, 160), ("a", 0)], 640),  # in any order
            ([("a", 0), (name, 160)], 840),  # up to the end
            ([("a", 0), ("b", 160)], 0),
        ):
            with self.subTest(parts):
                model = ModelFile(write_model(self.path(), parts=parts))
                self.assertEqual(model.table_bytes, size)
        needed = llama.memory_for(model, 0)
        model.table_bytes = 500
        self.assertEqual(llama.memory_for(model, 0), needed - 500)
        # The facts are complete, but the list of its parts is not.
        with open(model.path, "r+b") as file:
            file.truncate(model.size - 1000 - 60)
        model = ModelFile(model.path)
        self.assertEqual((model.table_bytes, model.context), (0, 32768))

    def test_several_files(self):
        folder = self.tempdir()
        first = write_model(f"{folder}/big-00001-of-00003.gguf")
        own = os.path.getsize(first)
        self.assertEqual(ModelFile(first).size, own)  # the others are missing
        for number, size in ((2, 1000), (3, 500)):
            with open(f"{folder}/big-{number:05}-of-00003.gguf", "wb") as file:
                file.truncate(size)
        self.assertEqual((ModelFile(first).size, size_of(first)), (own + 1500,) * 2)
        self.assertEqual(size_of(write_model(f"{folder}/a-00001-of-b.gguf")), own)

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
        with open(path, "rb") as file:
            data = file.read().replace(b"tokenizer.chat_template", b"tokenizer.chat_somewhat")
        with open(path, "wb") as file:
            file.write(data)
        with self.assertRaisesRegex(ToolError, "strange has the unknown type 77"):
            ModelFile(path)

    def test_eyes(self):
        """Which file lets a model see pictures? There may be some for other models, too."""

        def width(name, value):
            return [(name, 4, struct.pack("<I", value))]

        path = self.path("Tiny-Q8.gguf")
        model = ModelFile(write_model(path, width("gemma3.embedding_length", 2560)))
        self.assertEqual(model.find_eyes(), "")
        folder = os.path.dirname(path)
        for name, value, more in (
            ("mmproj-other.gguf", 1536, 0),
            ("mmproj-Tiny-f16.gguf", 2560, 900),
            ("mmproj-tiny-Q8.gguf", 2560, 100),
            ("tiny-mmproj.txt", 2560, 0),
        ):
            facts = width("clip.vision.projection_dim", value)
            with open(write_model(os.path.join(folder, name), facts), "ab") as file:
                file.write(b"\0" * more)
        with open(os.path.join(folder, "mmproj-broken.gguf"), "wb") as file:
            file.write(b"GGUF")
        self.assertEqual(model.find_eyes(), os.path.join(folder, "mmproj-tiny-Q8.gguf"))
        needed = llama.memory_for(model, 0)
        model.eyes = model.find_eyes()
        self.assertEqual(llama.memory_for(model, 0) - needed, os.path.getsize(model.eyes) * 3 // 2)
        # It does not say what fits.
        self.assertEqual(ModelFile(write_model(path)).find_eyes(), "")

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
            "--sleep-idle-seconds",
            *("--mcp-servers-config", "--api-key-file", "--swa-full", "--no-repack"),
            "--ui-config",
            *("--reasoning", "--mmproj", "--image-max-tokens"),
        }
        self.memory = {"total": 12_000_000_000}
        patch = mock.patch.object(llama.facts, "memory", side_effect=lambda: self.memory)
        patch.start()
        self.addCleanup(patch.stop)

    def command(self, **options):
        options = {"port": 8080, "known": self.known, **options}
        found = llama.command("llama-server", self.model, self.home, **options)
        self.assertEqual(found[0], "llama-server")
        more = options.get("more", ())
        words = found[1 : len(found) - len(more)]
        self.assertEqual(found[len(found) - len(more) :], [*more])
        for name in ("--swa-full", "--no-repack"):  # They have no value.
            if name in words:
                words.insert(words.index(name) + 1, "")
        return dict(zip(words[::2], words[1::2], strict=True))

    def test_for_a_phone(self):
        with mock.patch.object(llama, "fast_cores", return_value=(4, 5, 6, 7)):
            options = self.command()
        self.assertEqual(options["--model"], self.model.path)
        self.assertEqual(options["--parallel"], "1")
        self.assertEqual(options["--ctx-size"], "8192")
        self.assertEqual(options["--sleep-idle-seconds"], "600")
        self.assertEqual(options["--reasoning"], "off")
        self.assertNotIn("--reasoning", self.command(thinks=True))
        self.assertEqual(options["--threads"], "4")
        self.assertTrue(os.path.isfile(options["--chat-template-file"]))
        self.assertEqual(options["--api-key-file"], self.home.model_key)
        with mock.patch.object(llama, "fast_cores", return_value=()):
            self.assertNotIn("--threads", self.command())

    def test_pictures(self):
        self.assertNotIn("--image-max-tokens", self.command())
        options = self.command(more=["--mmproj", "x"])
        self.assertEqual((options.get("--mmproj"), options["--image-max-tokens"]), (None, "280"))
        self.model.eyes = self.model.path
        options = self.command()
        self.assertEqual(options["--mmproj"], self.model.path)
        self.assertEqual(options["--image-max-tokens"], "280")

    def test_room(self):
        self.model.context = 2048
        self.assertEqual(self.command()["--ctx-size"], "2048")
        self.model.context = 0
        self.assertEqual(self.command()["--ctx-size"], "8192")
        self.assertIn("--swa-full", self.command())
        # Remembering all tokens in all layers would need more than going back to a few states.
        options = self.command(context=20000)
        self.assertEqual(options["--ctx-size"], "20000")
        self.assertNotIn("--swa-full", options)

    def test_little_memory(self):
        self.model.size = 4_130_000_000
        self.model.token_bytes = 139_264  # Gemma 3 with 4 billion parameters
        self.assertAlmostEqual(llama.memory_for(self.model, 8192) / 1e9, 5.48, places=2)
        for total, room in ((12.0, 8192), (7.4, 8192), (7.0, 4096), (4.0, 4096), (0.0, 8192)):
            with self.subTest(total):
                self.memory = {"total": int(total * 1e9)} if total else {}
                self.assertEqual(llama.room_for(self.model), room)
        for total, needs_less in ((7.4, False), (7.0, False), (6.0, True), (0.0, False)):
            with self.subTest(total):
                self.memory = {"total": int(total * 1e9)} if total else {}
                self.assertEqual("--no-repack" in self.command(), needs_less)
        self.memory = {"total": 1_000_000_000}
        self.assertEqual(self.command(context=6000)["--ctx-size"], "6000")
        self.model.context = 6000  # Half of it would be too little.
        self.assertEqual(llama.room_for(self.model), 6000)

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

    def test_what_the_page_tells_the_model(self):
        settings = json.loads(self.command()["--ui-config"])
        self.assertIs(settings["showSystemMessage"], False)
        text = settings["systemMessage"]
        self.assertIn("assistant on the user's phone. The notes, lists and plans", text)
        # Its tools are called like this there: the name of the server and that of the tool.
        with open(self.command()["--mcp-servers-config"], encoding="utf-8") as file:
            [server] = json.load(file)["mcpServers"]
        app = Hallway(builtin=False)
        app.share.folder(self.tempdir(), "notes")
        with app, app.client() as client:
            names = {f"{server}_{tool['name']}" for tool in client.list_tools()}
        found = re.findall(r"\w+_\w+", text)
        self.assertEqual(len(found), 2)
        self.assertLessEqual(set(found), names)
        # The template for Gemma 3 takes these names out.
        with open(llama.template(), encoding="utf-8") as file:
            self.assertIn(f"replace('{llama._USE_THESE}'", file.read())
        self.assertIn(llama._USE_THESE, text)
        settings = json.loads(self.command(system="You are a {pirate}.")["--ui-config"])
        self.assertIn("You are a {pirate}. The notes", settings["systemMessage"])
        self.assertNotIn("--ui-config", self.command(tools=False))
        self.assertNotIn("--ui-config", self.command(more=["--ui-config", "{}"]))

    def test_other_versions_and_models(self):
        self.model.template = "{{ tools }}"
        self.assertNotIn("--chat-template-file", self.command())
        self.is_full = False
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

    def prepare(self, *tools):
        """Begin a chat. Returns the agent, and the steps until it was ready."""
        agent = self.agent(self.fake, *tools, kept=self.kept())
        self.fake.requests.clear()
        with mock.patch("hallway.chat.agent.WORTH_SECONDS", 0):
            return agent, list(agent.prepare())

    def test_only_once(self):
        _, steps = self.prepare(echo)
        self.assertEqual((steps[0].done, steps[0].total), (3, 9))
        read = [body for path, _, body in self.fake.requests if path == "/completion"]
        self.assertEqual(len(read), 1)
        self.assertEqual(read[0]["n_predict"], 0)
        # It ends where a conversation begins, and contains neither files nor the date.
        self.assertRegex(read[0]["prompt"], "<assistant>OK.\n<user>$")
        self.assertIn("def echo", read[0]["prompt"])
        self.assertNotIn(time.strftime("%Y"), read[0]["prompt"])
        # It is loaded again at once, without the states that nobody needs.
        self.assertEqual(self.slots(), ["save", "restore"])
        self.assertEqual(self.paths()[-1], "/v1/chat/completions")
        # After the next start of llama-server, it remembers.
        self.prepare(echo)
        self.assertNotIn("/completion", self.paths())
        self.assertEqual(self.slots(), ["restore"])
        self.assertEqual(self.paths()[-1], "/v1/chat/completions")

    def slots(self):
        """What was done with the files since the last look."""
        return [path.partition("=")[2] for path in self.paths() if "/slots/0" in path]

    def test_not_worth_it(self):
        """There is no file, and to ask for one would make llama-server forget everything."""
        agent = self.agent(self.fake, kept=self.kept())
        self.fake.requests.clear()
        list(agent.prepare())
        self.assertEqual(self.paths().count("/completion"), 1)
        agent.ask("Hi")
        list(agent.recall())
        self.assertEqual(self.paths().count("/completion"), 1)
        self.assertEqual(self.slots(), [])

    def test_a_folder_elsewhere(self):
        """What the model has written for this program can be used, wherever it is."""
        found = Kept(LocalModel(self.fake.url), "/nowhere")
        self.assertTrue(found.keep("some tools"))
        found.note("other tools")
        self.assertTrue(found.recall("some tools"))
        self.assertFalse(found.recall("other tools"))

    def test_without_files(self):
        agent = self.agent(self.fake)
        self.fake.requests.clear()
        list(agent.prepare())
        self.assertEqual(self.paths(), ["/v1/chat/completions"])

    def test_other_servers(self):
        """Which know nothing of all this."""
        del self.fake.pages["/slots/0?action=save"], self.fake.pages["/slots/0?action=restore"]
        self.fake.pages["/slots/0?action=save"] = (501, {"error": {"message": "not supported"}})
        self.fake.pages["/slots/0?action=restore"] = (501, {"error": {"message": "no"}})
        self.prepare()
        self.assertEqual(self.paths()[-1], "/v1/chat/completions")
        self.fake.pages["/apply-template"] = (404, {})
        self.prepare()
        self.assertEqual({*self.paths()}, {"/apply-template", "/v1/chat/completions"})
        self.assertEqual(self.paths()[-1], "/v1/chat/completions")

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
        agent, _ = self.prepare(echo)

        def ask(question="Hi"):
            self.fake.requests.clear()
            agent.ask(question)
            self.assertEqual(self.paths()[-1], "/v1/chat/completions")
            return self.slots()

        for number, wanted in ((5, []), (6, ["restore"]), (6, [])):
            task = number
            self.assertEqual(ask(), wanted)
        # Nobody knows what happened after a question that was not answered.
        self.fake.status = (500, {"message": "oh"})
        with self.assertRaises(ToolError):
            agent.ask("Hi")
        self.fake.status = None
        task = 7
        self.assertEqual(ask(), [])
        self.fake.pages["/props"][1]["is_sleeping"] = True
        self.assertEqual(ask(), ["restore"])
        self.fake.pages["/props"][1]["is_sleeping"] = False
        self.assertEqual(ask(), [])
        # Other servers do not tell. Then it makes no difference either.
        for page in ((404, {}), (200, {}), (200, []), (200, [{"id": 0}]), (200, [5])):
            self.fake.pages["/slots"] = page
            ask()
            self.assertEqual(ask(), [])

    def test_two_that_begin_differently(self):
        self.fake.pages["/slots"] = (200, [{"id": 0, "id_task": 1}])
        shared = self.kept()
        agents = [self.agent(self.fake, echo, kept=shared, system=word) for word in ("A", "B")]
        found = []
        for index in (0, 0, 1, 1, 0):
            self.fake.requests.clear()
            with mock.patch("hallway.chat.agent.WORTH_SECONDS", 0):
                list(agents[index].recall())
            agents[index].ask("Hi")
            found.append(self.slots())
        new = ["save", "restore"]
        self.assertEqual(found, [new, [], new, [], ["restore"]])

    def test_new_tools(self):
        """There may be other tools at any time. Then the file does not fit any more."""
        app = Hallway("test", calls_per_minute=0)
        agent = self.agent(self.fake, echo, app=app, kept=self.kept())
        with mock.patch("hallway.chat.agent.WORTH_SECONDS", 0):
            list(agent.prepare())
        app.tools.remove("echo")
        self.fake.requests.clear()
        agent.ask("Hi")
        self.assertEqual(self.slots(), [])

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
            self.assertFalse(self.kept().recall("tools"))
        self.fake.pages["/props"] = before
        self.assertTrue(self.kept().recall("tools"))


PROGRAM = """#!{python}
import sys
sys.path.insert(0, {root!r})
if "--help" in sys.argv:
    print("--model --port --ctx-size --mcp-servers-config --api-key-file --slot-save-path")
    print("--reasoning --mmproj --image-max-tokens --ui-config")
    sys.exit()
print("loading", *sys.argv[1:], flush=True)
{more}
import time
from tests.test_05_chains import FakeModel
fake = FakeModel(int(sys.argv[sys.argv.index("--port") + 1]))
fake.pages["/props"] = (200, {{
    "modalities": {{"vision": "--mmproj" in sys.argv}},
    "model_path": "tiny.gguf",
    "default_generation_settings": {{"n_ctx": 8192}},
    "chat_template_caps": {{"supports_tools": True}},
}})
while True:
    time.sleep(1)
"""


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
        self.assertIn("such as: hallway llama 1B\n", text)
        self.assertIn(second, self.succeed("llama", "1b", "--print"))
        self.assertIn(first, self.succeed("llama", first, "--print"))
        self.fail_with("there is no model 27b", "llama", "27b", "--print")

    def test_a_part_of_the_name(self):
        for names, expected in (
            (["gemma-4-E2B-it-Q4_0.gguf", "gemma-3-270m-it-Q8_0.gguf"], "E2B"),
            (["gemma-4-E2B-it-Q4_0.gguf", "gemma-4-E2B-it-Q8_0.gguf"], "Q4_0"),
            (["a-b-Q4.gguf", "a-c-Q4.gguf", "x-b-Q4.gguf"], "a-b"),
            (["tiny.gguf", "tiny-2.gguf"], "'/m y/0/tiny.gguf'"),
        ):
            with self.subTest(names):
                paths = [f"/m y/{number}/{name}" for number, name in enumerate(names)]
                self.assertEqual(llama_command._only_of(paths), expected)

    def fail_quietly(self, *arguments):
        code, output, _ = self.run_command(*arguments)
        self.assertEqual(code, 1)
        return output

    def test_options(self):
        self.model_file()
        text = self.succeed("llama", "--print", "--context", "4096", "--", "--threads", "3")
        self.assertIn("--ctx-size 4096", text)
        self.assertRegex(text, "--threads 3$")
        self.assertEqual(text.count("--threads"), 1)
        self.assertIn("--port 8080", text)
        self.assertIn("--reasoning off", text)
        self.succeed("config", "model_thinks", "on")
        self.assertNotIn("--reasoning", self.succeed("llama", "--print"))
        self.assertIn("You are a helpful assistant", self.succeed("llama", "--print"))
        self.succeed("config", "instructions", "Lists are in lists.")
        text = self.succeed("llama", "--print")
        self.assertIn("phone.\\nLists are in lists. The notes", text)
        self.succeed("config", "chat.system", "Be brief.")
        text = self.succeed("llama", "--print")
        self.assertIn('"Be brief.\\nLists are in lists. The notes', text)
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

    def test_pictures(self):
        """llama.cpp has downloaded a file for them, whose path nobody wants to type."""
        facts = [("gemma3.embedding_length", 4, struct.pack("<I", 7))]
        self.model_file(facts=facts)
        self.fail_with("no file next to ~/models/tiny.gguf", "llama", "--pictures")
        facts = [("clip.vision.projection_dim", 4, struct.pack("<I", 7))]
        eyes = self.model_file("mmproj-tiny.gguf", facts=facts)
        self.assertIn(f"--mmproj {eyes}", self.succeed("llama", "--pictures", "--print"))
        self.assertNotIn("--mmproj", self.succeed("llama", "--print"))
        screen = self.screen("--pictures")
        screen.wait_for('hallway chat "What is on @photo.jpg?"')
        screen.wait_for("Ctrl+C ends it.")
        screen.type("\x03")
        self.assertEqual(screen.process.wait(10), 0)

    def test_closing_the_terminal(self):
        """Else the model would stay in memory, and nobody would know."""
        self.model_file()
        for number, arguments, last in (
            (signal.SIGHUP, [], "Ctrl+C ends it."),
            (signal.SIGTERM, [], "Ctrl+C ends it."),
            (signal.SIGHUP, ["--chat"], "> "),
        ):
            with self.subTest(number.name, arguments=arguments):
                screen = self.screen(*arguments)
                screen.wait_for(last)
                screen.process.send_signal(number)
                self.assertEqual(screen.process.wait(10), 128 + number)
                self.assertEnded()

    def test_ctrl_c_twice(self):
        """llama-server needs a moment to end, and the second one may not leave it behind."""
        slow = "lambda *_: (time.sleep(0.5), os._exit(0))"
        self.install(f"import os, signal, time\nsignal.signal(signal.SIGTERM, {slow})")
        self.model_file()
        screen = self.screen()
        screen.wait_for("Ctrl+C ends it.")
        for _ in range(2):
            screen.type("\x03")
            time.sleep(0.1)
        self.assertEqual(screen.process.wait(10), 0)
        self.assertEnded()

    def test_a_signal_at_a_bad_moment(self):
        """In the middle of the start, or while Python has a lock and asks about the process."""
        self.model_file()
        code = """
import os, signal, subprocess, sys, threading
from hallway.cli import main

class Lock:
    def __init__(self):
        self.lock = threading.Lock()
        self.is_first = True

    def acquire(self, *arguments):
        taken = self.lock.acquire(*arguments)
        if self.is_first:
            self.is_first = False
            os.kill(os.getpid(), signal.SIGTERM)
        return taken

    def release(self, *_):
        self.lock.release()

    __enter__, __exit__ = acquire, release

class Popen(subprocess.Popen):
    def __init__(self, command, **options):
        super().__init__(command, **options)
        if "--port" in command:
            print(self.pid, flush=True)
            if sys.argv[1] == "start":
                os.kill(os.getpid(), signal.SIGTERM)
            else:
                self._waitpid_lock = Lock()

subprocess.Popen = Popen
sys.exit(main(["llama", "--port", sys.argv[2]]))
"""
        for moment in ("start", "poll"):
            with self.subTest(moment):
                command = [*python_command(code), moment, str(self.port)]
                process = subprocess.Popen(command, stdout=subprocess.PIPE, text=True)
                with process, contextlib.ExitStack() as after:
                    after.callback(process.kill)
                    number = int(process.stdout.readline())
                    after.callback(self.end, number)
                    self.assertEqual(process.wait(10), 128 + signal.SIGTERM)
                    with self.assertRaises(ProcessLookupError):
                        os.kill(number, 0)

    @staticmethod
    def end(number):
        with contextlib.suppress(ProcessLookupError):
            os.kill(number, signal.SIGKILL)

    def test_a_signal_that_the_main_thread_does_not_see(self):
        """It may also come just before the main thread falls asleep."""
        code = """
import signal, subprocess, sys, threading, time
from hallway.cli import llama
from hallway.server.signals import Bell

def interrupt():
    time.sleep(0.2)
    signal.pthread_kill(threading.get_ident(), signal.SIGTERM)

def wait(bell):
    process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        llama._wait_for_end(process, bell)
    finally:
        process.kill()

def chat(bell):
    with llama._interrupted_at_once(bell):
        sys.stdin.readline()

threading.Thread(target=interrupt, daemon=True).start()
with Bell("SIGTERM", "SIGCHLD") as bell:
    globals()[sys.argv[1]](bell)
"""
        for what in ("wait", "chat"):
            with self.subTest(what):
                command = [*python_command(code), what]
                pipe = subprocess.PIPE
                with subprocess.Popen(command, stdin=pipe, stderr=pipe) as process:
                    self.assertEqual(process.wait(10), 128 + signal.SIGTERM)
                    self.assertEqual(process.stderr.read(), b"")

    def test_it_ends_by_itself(self):
        before = signal.getsignal(signal.SIGCHLD)
        for seconds in (0, 0.2):
            with self.subTest(seconds):
                code = f"import sys, time; time.sleep({seconds}); sys.exit(3)"
                process = subprocess.Popen([sys.executable, "-c", code])
                if not seconds:
                    os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOWAIT)
                with Bell("SIGCHLD") as bell:
                    self.assertEqual(llama_command._wait_for_end(process, bell), 3)
                self.assertIs(signal.getsignal(signal.SIGCHLD), before)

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
        self.fail_with("needs less memory with", "llama", "--port", port)
        path = os.path.join(self.phone, "models", "tiny.gguf")
        with (
            mock.patch("hallway.device.facts.memory", return_value={"total": 900_000_000}),
            open(path, "rb"),
        ):
            self.fail_with("Android may end it", "llama", "--port", port)


if __name__ == "__main__":
    unittest.main()
