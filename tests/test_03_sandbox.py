"""Plugins: loading, changing, limiting and stopping them."""

from __future__ import annotations

import errno
import json
import os
import signal
import socket
import subprocess
import sys
import textwrap
import time
import unittest
from unittest import mock

from hallway import PluginFolder, Registry, Sandbox, SandboxLimits, Tools
from hallway.client import Client
from hallway.errors import RequestCancelled, RpcError
from hallway.sandbox import guard as guards, limits, process
from hallway.sandbox.guard import Guard, NotAllowed, code_folders, refusal_in
from hallway.sandbox.needs import Needs
from hallway.server.cancel import CancelToken

from .support import ROOT, ServerCase, in_thread, python_command, wait_until


def is_gone(pid):
    """Whether a process has ended. Its parent may not have noticed yet."""
    try:
        os.kill(pid, 0)
        with open(f"/proc/{pid}/stat", encoding="ascii") as file:
            return file.read().split()[2] == "Z"
    except ProcessLookupError:
        return True
    except OSError:  # there is no /proc, or it has ended between the two lines
        return False


class PluginCase(ServerCase):
    isolate = True

    def setUp(self):
        super().setUp()
        self.base = os.path.realpath(self.tempdir())
        self.plugins = os.path.join(self.base, "plugins")
        self.data = os.path.join(self.base, "data")
        os.mkdir(self.plugins)

    def write(self, name, source):
        """Create or change a plugin."""
        path = os.path.join(self.plugins, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as file:
            file.write("from hallway import *\n" + textwrap.dedent(source))
        return path

    def start(self, **options):
        server = self.server(start=False)
        self.sandbox = Sandbox(SandboxLimits(**options), isolate=self.isolate)
        self.registry = server.mount(Registry(os.path.join(self.base, "registry.db")))
        self.folder = PluginFolder(self.plugins, data=self.data, sandbox=self.sandbox)
        self.registry.add_folder(self.folder)
        server.mount(Tools(self.registry, calls_per_minute=0))
        server.start()
        return server

    def refresh(self):
        registry = self.registry
        registry.refresh(force=True)
        # If another thread is at it, the call returns at once.
        wait_until(lambda: not (registry._refresh_again or registry._refreshing.locked()))

    def names(self):
        self.refresh()
        return [entry.key for entry in self.registry.entries("tool")]

    def text(self, result):
        return "\n".join(block["text"] for block in result["content"])

    def assertFails(self, result, *fragments):
        self.assertTrue(result.get("isError"), result)
        for fragment in fragments:
            self.assertIn(fragment, self.text(result))


class Plugins(PluginCase):
    """What works the same with and without processes."""

    def test_calls(self):
        self.write(
            "demo.py",
            """
            import datetime, os
            from typing import Annotated

            @tool(read_only=True)
            def wait(day: datetime.date, days: Annotated[int, Field(ge=1)] = 1) -> dict:
                "Adds days."
                return {"day": day + datetime.timedelta(days)}

            @tool
            def facts(ctx) -> list[str]:
                with open(os.path.join(ctx.data_dir, "x"), "a") as file:
                    file.write("x")
                left = "in time" if 0 < ctx.time_left <= 9 else "?"
                return [ctx.client, ctx.data_dir, left, str(os.path.getsize(file.name))]

            facts.__hallway__[0].timeout = 9
            """,
        )
        client = self.client(self.start(), name="me")
        [_, wait] = client.list_tools()
        self.assertEqual(wait["description"], "Adds days.")
        self.assertEqual(wait["annotations"], {"readOnlyHint": True})
        result = client.call_tool("wait", {"day": "2026-12-31", "days": "2"})
        self.assertEqual(result["structuredContent"], {"day": "2027-01-02"})
        folder = os.path.join(self.data, "demo")
        for count in ("1", "2"):
            result = client.call_tool("facts")
            self.assertEqual(result["structuredContent"], ["me", folder, "in time", count])
        self.assertFails(client.call_tool("wait", {"days": 0}), '"day"', "days")

    def test_room_for_the_result(self):
        self.write("demo.py", "@tool\ndef room(ctx) -> str:\n    return str(ctx.max_text)")
        client = self.client(self.start())
        for wanted, expected in ((None, "20000"), (900, "900"), (900_000, "20000")):
            with self.subTest(wanted):
                self.assertEqual(self.text(client.call_tool("room", max_text=wanted)), expected)

    def test_failures(self):
        self.write(
            "demo.py",
            """
            import sys
            from hallway import RpcError

            @tool
            def fail(kind: str) -> str:
                if kind == "said":
                    raise ToolError("Try something else.")
                if kind == "rpc":
                    raise RpcError(-5, "raw", {"a": 1})
                if kind == "exit":
                    sys.exit(3)
                if kind == "json":
                    return Result("x", meta={"a": object()})
                return {}[kind]
            """,
        )
        client = self.client(self.start())
        self.assertFails(client.call_tool("fail", {"kind": "x"}), "KeyError: 'x'")
        self.assertLogged("return {}[kind]", "warning")
        result = client.call_tool("fail", {"kind": "said"})
        self.assertFails(result)
        self.assertEqual(self.text(result), "Try something else.")
        with self.assertRaises(RpcError) as caught:
            client.call_tool("fail", {"kind": "rpc"})
        self.assertEqual((caught.exception.code, caught.exception.data), (-5, {"a": 1}))
        self.assertFails(client.call_tool("fail", {"kind": "exit"}), "ended itself")
        self.assertFails(client.call_tool("fail", {"kind": "json"}), "type object")
        self.assertFails(client.call_tool("fail", {"kind": "x"}), "KeyError")

    def test_refusals(self):
        allowed = os.path.join(self.base, "allowed")
        os.mkdir(allowed)
        with open(os.path.join(allowed, "a.txt"), "w", encoding="utf-8") as file:
            file.write("fine")
        os.symlink("/", os.path.join(allowed, "root"))
        self.write(
            "demo.py",
            f"""
            import os, socket, subprocess, urllib.request

            NEEDS = {{"read": [{allowed!r}]}}

            @tool
            def read(path: str) -> str:
                with open(path) as file:
                    return file.read()

            @tool
            def write(path: str) -> str:
                with open(path, "w") as file:
                    file.write("x")

            @tool
            def fetch(url: str) -> str:
                return urllib.request.urlopen(url, timeout=1).read()

            @tool
            def run(program: str) -> str:
                return subprocess.run([program], capture_output=True).stdout

            @tool
            def hide(path: str) -> str:
                try:
                    os.listdir(path)
                except OSError:
                    return "empty"
            """,
        )
        client = self.client(self.start())
        inside = os.path.join(allowed, "a.txt")
        self.assertEqual(self.text(client.call_tool("read", {"path": inside})), "fine")
        secret = os.path.join(self.base, "secret.txt")
        self.assertFails(
            client.call_tool("read", {"path": secret}),
            f"demo.py is not allowed to read {secret}. Its NEEDS let it read only in {allowed}.",
        )
        through_link = os.path.join(allowed, "root", secret[1:])
        self.assertFails(client.call_tool("read", {"path": through_link}), "not allowed to read")
        self.assertFails(client.call_tool("write", {"path": inside}), "let it change no files")
        self.assertFails(
            client.call_tool("fetch", {"url": "http://127.0.0.1:9/"}), "do not mention the network"
        )
        self.assertFails(
            client.call_tool("run", {"program": "ls"}), "run ls. Its NEEDS do not mention programs"
        )
        # The plugin does not tell what happened, so the log has to.
        self.assertEqual(self.text(client.call_tool("hide", {"path": self.base})), "empty")
        self.assertLogged(f"demo.py is not allowed to read {self.base}.", "info")
        self.assertLogged(f"demo.py may read {allowed}", "info")

    QUESTIONS = """
        import datetime

        STARTS = []

        @tool
        def ask(ctx) -> str:
            STARTS.append(1)
            answer = ctx.ask("When?", day=datetime.date)
            if answer is None:
                return "never"
            sure = ctx.confirm(f"{answer['day']:%A}?")
            return f"{sure} {ctx.sample('Word?')} {len(ctx.roots())}"

        @tool
        def careful(ctx) -> str:
            try:
                return str(ctx.confirm("Sure?"))
            except ToolError as exc:
                return f"Without asking, because: {exc}"
        """

    def test_questions(self):
        self.write("demo.py", self.QUESTIONS)
        server = self.start()

        def answer(params):
            content = {"day": "2026-12-24"} if params["requestedSchema"]["properties"] else {}
            return {"action": "accept", "content": content}

        def sample(params):
            return {"role": "assistant", "content": {"type": "text", "text": "ho"}, "model": "m"}

        for protocol in ("modern", "legacy"):
            with self.subTest(protocol):
                options = {"on_sample": sample, "roots": [{"uri": "file:///"}]}
                client = self.client(server, protocol=protocol, on_elicit=answer, **options)
                self.assertEqual(self.text(client.call_tool("ask")), "True ho 1")
                client = self.client(
                    server, protocol=protocol, on_elicit=lambda _: {"action": "decline"}, **options
                )
                self.assertEqual(self.text(client.call_tool("ask")), "never")
                silent = self.client(server, protocol=protocol)
                if protocol == "legacy":
                    self.assertFails(silent.call_tool("ask"), "the app in use cannot ask them")
                    continue
                with self.assertRaisesRegex(RpcError, "the app in use cannot ask them") as caught:
                    silent.call_tool("ask")
                needed = {"requiredCapabilities": {"elicitation": {}}}
                self.assertEqual(caught.exception.data, needed)

    def test_a_client_that_refuses_to_answer(self):
        self.write("demo.py", self.QUESTIONS)

        def refuse(params):
            raise RuntimeError("closed")

        client = self.client(self.start(), protocol="legacy", on_elicit=refuse)
        self.assertFails(client.call_tool("ask"), "The client refused elicitation/create")
        self.assertIn("Without asking", self.text(client.call_tool("careful")))

    def test_thinking_does_not_count(self):
        self.write("demo.py", self.QUESTIONS)

        def think(params):
            time.sleep(0.5)
            return {"action": "accept"}

        client = self.client(self.start(call_seconds=0.3), protocol="legacy", on_elicit=think)
        self.assertEqual(self.text(client.call_tool("careful")), "True")

    def test_progress_and_log(self):
        self.write(
            "demo.py",
            """
            import time

            @tool
            def work(ctx):
                for step in range(20):
                    ctx.progress(step, 20)
                ctx.log({"a": 1}, "warning")
                ctx.progress(20, 20, "done")
            """,
        )
        server = self.start()
        for protocol in ("modern", "legacy"):
            with self.subTest(protocol):
                steps, logs = [], []
                client = self.client(
                    server, protocol=protocol, on_log=logs.append, log_level="info"
                )
                client.call_tool("work", on_progress=lambda *step: steps.append(step))
                wait_until(lambda: steps and steps[-1][0] == 20, what="the progress")
                self.assertEqual(steps[0], (0, 20, None))
                self.assertEqual(steps[-1], (20, 20, "done"))
                self.assertEqual((logs[0]["data"], logs[0]["logger"]), ({"a": 1}, "demo.py"))

    def test_time_is_up(self):
        self.write(
            "demo.py",
            """
            import os, time

            @tool
            def loop(ctx):
                try:
                    while True:
                        time.sleep(0.01)
                except Exception:
                    pass
                finally:
                    with open(ctx.data_dir + "/ended", "w"):
                        pass

            @tool(timeout=20)
            def quick() -> int:
                return 1
            """,
        )
        client = self.client(self.start(call_seconds=0.2))
        started = time.monotonic()
        self.assertFails(client.call_tool("loop"), "loop took longer than 0.2 seconds")
        self.assertLess(time.monotonic() - started, 3)
        self.assertTrue(os.path.exists(os.path.join(self.data, "demo", "ended")))
        self.assertEqual(client.call_tool("quick")["structuredContent"], 1)

    def test_cancelled(self):
        self.write(
            "demo.py",
            """
            import time

            @tool
            def loop(ctx):
                ctx.log("begun")
                while True:
                    time.sleep(0.01)
            """,
        )
        logs = []
        client = self.client(self.start(), on_log=logs.append, log_level="info")
        for _ in range(3):
            token = CancelToken()
            logs.clear()
            call = in_thread(lambda token=token: client.call_tool("loop", cancel=token))
            wait_until(lambda: logs, what="the call to begin")
            token.cancel()
            with self.assertRaises(RequestCancelled):
                call()
        wait_until(lambda: not [s for s in self.sandbox.status() if s["busy"]], what="the end")
        self.assertNothingLoggedAbove("warning")

    def test_new_versions(self):
        path = self.write("demo.py", "@tool\ndef one() -> int: return 1")
        client = self.client(self.start())
        self.assertEqual(client.call_tool("one")["structuredContent"], 1)
        with client.listen(tools=True) as changes:
            self.write("demo.py", "@tool\ndef one() -> int: return 2\n@tool\ndef two(): pass")
            self.refresh()
            self.assertEqual(changes.get(5)[0], "notifications/tools/list_changed")
        self.assertEqual(client.call_tool("one")["structuredContent"], 2)

        # The last version that worked stays until the mistake is corrected.
        self.write("demo.py", "@tool\ndef one( -> int: return 3")
        self.assertEqual(self.names(), ["one", "two"])
        self.assertLogged("(demo.py, line 3)", "warning")
        self.assertEqual(client.call_tool("one")["structuredContent"], 2)
        self.assertEqual(self.sandbox.trim(), 1)
        self.assertFails(client.call_tool("one"), "not possible right now", "SyntaxError", "line 3")

        self.write("demo.py", "@tool\ndef one() -> int: return 4")
        self.assertEqual(self.names(), ["one"])
        self.assertEqual(client.call_tool("one")["structuredContent"], 4)
        os.unlink(path)
        with self.assertRaisesRegex(RpcError, "Unknown tool: one"):
            self.refresh()
            client.call_tool("one")

    def test_other_files(self):
        """Files that begin with an underscore are shared by the plugins next to them."""
        self.write("_shared.py", "VALUE = 1")
        self.write("one.py", "from _shared import VALUE\n@tool\ndef one() -> int: return VALUE")
        self.write("pack/__init__.py", "from .part import *")
        self.write("pack/part.py", "@tool\ndef part() -> int: return 1")
        client = self.client(self.start())
        self.assertEqual(self.names(), ["one", "part"])
        self.write("_shared.py", "VALUE = 2")
        self.write("pack/part.py", "@tool\ndef part() -> int: return 2")
        self.refresh()
        self.assertEqual(client.call_tool("one")["structuredContent"], 2)
        self.assertEqual(client.call_tool("part")["structuredContent"], 2)

    def test_plugins_that_cannot_be_loaded(self):
        self.write("a.py", "import nothing_like_this")
        self.write("b.py", "NEEDS = {'files': ['~']}")
        self.write("c.py", "NEEDS = {'read': [x]}")
        self.write("d.py", "import time\ntime.sleep(5)")
        self.write("e.py", "@tool\ndef e(a: Sandbox): pass")
        self.write("f.py", "@tool(read_onyl=True)\ndef f(): pass")
        self.write("g.py", "open('/etc/hostname', 'w')")
        self.write("h.py", "x = 1")
        self.write("i.py", "@tool\ndef good(): pass")
        self.start(start_seconds=0.7)
        self.assertEqual(self.names(), ["good"])
        errors = {os.path.basename(p): e for p, e in self.registry.status()["errors"].items()}
        for name, text in (
            ("a.py", "ModuleNotFoundError: No module named 'nothing_like_this'"),
            ("b.py", "'files' is unknown; use read, write"),
            ("c.py", "line 2: NEEDS must be written out"),
            ("d.py", "loading takes longer than 0.7 seconds"),
            ("e.py", "tool e: parameter a: Sandbox is not a type"),
            ("f.py", "tool() has no option 'read_onyl'"),
            ("g.py", "g.py is not allowed to change /etc/hostname"),
        ):
            with self.subTest(name):
                self.assertIn(text, errors.pop(name))
        self.assertEqual(errors, {})
        self.assertLogged("h.py offers nothing; is there an @tool missing?", "warning")

    def test_a_call_while_the_file_changes(self):
        """The client knows the old definition, so the new code must not run."""
        self.write("demo.py", "@tool\ndef one(a: int) -> int: return a")
        client = self.client(self.start())
        entry = self.registry.get("tool", "one")
        self.sandbox.trim()
        self.write("demo.py", "@tool\ndef one(b: int, a: int = 5) -> int: return b")
        with mock.patch.object(self.registry, "refresh"):
            self.assertFails(client.call_tool("one", {"a": 1}), "demo.py has just changed")
        self.refresh()
        self.assertIsNot(self.registry.get("tool", "one"), entry)
        self.assertEqual(client.call_tool("one", {"b": 1})["structuredContent"], 1)

    def test_known_plugins_are_not_loaded_again(self):
        self.write("demo.py", "@tool\ndef one() -> int: return 1")
        self.start().stop()
        with mock.patch.object(Sandbox, "load", side_effect=AssertionError):
            server = self.start()
            client = self.client(server)
            self.assertEqual([found["name"] for found in client.list_tools()], ["one"])
            self.assertEqual(self.sandbox.status(), [])
            self.assertEqual(client.call_tool("one")["structuredContent"], 1)


class PluginsInside(Plugins):
    """The same, inside the server. For systems that forbid other processes."""

    isolate = False

    def test_calls_that_never_end(self):
        """A thread that hangs in a system function cannot be interrupted."""
        self.write(
            "demo.py",
            """
            import time

            @tool
            def hang():
                time.sleep(4)

            @tool
            def quick() -> int:
                return 1
            """,
        )
        client = self.client(self.start(call_seconds=0.05))
        with mock.patch("hallway.sandbox.inprocess.GRACE_SECONDS", 0.05):
            for _ in range(3):
                self.assertFails(client.call_tool("hang"), "took longer than 0.05 seconds")
        self.assertFails(client.call_tool("quick"), "the server has to be restarted")
        self.assertLogged("a call hangs and cannot be stopped", "warning")

    def test_the_server_itself_is_not_limited(self):
        self.write("demo.py", "@tool\ndef one(): open('/etc/passwd', 'w')")
        client = self.client(self.start())
        self.assertFails(client.call_tool("one"), "not allowed")
        with open(os.path.join(self.base, "file"), "w", encoding="utf-8") as file:
            file.write("x")


class Processes(PluginCase):
    """What only a process of its own can do."""

    def test_crashes(self):
        self.write(
            "demo.py",
            """
            import os, signal

            @tool
            def die(how: str) -> str:
                if how == "exit":
                    print("cannot go on")
                    os._exit(3)
                if how == "signal":
                    os.kill(os.getpid(), signal.SIGSEGV)
                if how == "killed":
                    os.kill(os.getpid(), signal.SIGKILL)
                return "alive"
            """,
        )
        client = self.client(self.start())
        for how, *texts in (
            ("exit", "die crashed: its process ended with exit code 3\ncannot go on"),
            ("signal", "die crashed: its process ended with SIGSEGV"),
            ("killed", "the system ended its process, probably because memory was short"),
        ):
            with self.subTest(how):
                self.assertFails(client.call_tool("die", {"how": how}), *texts)
                self.assertEqual(self.text(client.call_tool("die", {"how": "no"})), "alive")
        self.write("other.py", "import os\nos._exit(1)")
        self.refresh()
        [error] = self.registry.status()["errors"].values()
        self.assertIn("loading failed: its process ended with exit code 1", error)

    def test_a_process_that_died_while_idle(self):
        self.write("demo.py", "@tool\ndef one() -> int: return 1")
        client = self.client(self.start())
        client.call_tool("one")
        [status] = self.sandbox.status()
        os.kill(status["pid"], signal.SIGKILL)
        wait_until(lambda: not self.sandbox._runners[0].usable, what="the end")
        self.assertEqual(client.call_tool("one")["structuredContent"], 1)
        self.assertNotEqual(self.sandbox.status()[0]["pid"], status["pid"])

    MEMORY = """
        NEEDS = {"memory_mb": 64}
        kept = []

        @tool
        def fill(mb: int) -> int:
            kept.append(b"x" * (mb << 20))
            return len(kept)
        """

    def test_memory(self):
        self.write("demo.py", self.MEMORY)
        client = self.client(self.start())
        self.assertFails(
            client.call_tool("fill", {"mb": 200}), "It needs more memory than the 64 MB it may use"
        )
        self.assertEqual(self.sandbox.status(), [])  # it is replaced
        self.assertEqual(client.call_tool("fill", {"mb": 1})["structuredContent"], 1)

    def test_memory_that_the_kernel_does_not_limit(self):
        self.write(
            "slow.py",
            """
            import time
            NEEDS = {"memory_mb": 40, "programs": ["true"]}  # so there is no hard limit

            @tool
            def grow() -> int:
                kept = []
                while True:
                    kept.append(b"x" * (1 << 20))
                    time.sleep(0.01)
            """,
        )
        client = self.client(self.start())
        self.assertFails(client.call_tool("grow"), "more memory than the 40 MB it may use")

    def test_a_process_that_keeps_memory_is_replaced(self):
        self.write("demo.py", self.MEMORY.replace("64", "200"))
        client = self.client(self.start())
        self.assertEqual(client.call_tool("fill", {"mb": 10})["structuredContent"], 1)
        self.assertEqual(client.call_tool("fill", {"mb": 60})["structuredContent"], 2)
        self.assertEqual(self.sandbox.status(), [])
        self.assertEqual(client.call_tool("fill", {"mb": 1})["structuredContent"], 1)

    def test_large_results(self):
        self.write("demo.py", "@tool\ndef much(n: int) -> str: return 'é' * n")
        client = self.client(self.start(max_result_mb=0.1))
        self.assertFalse(client.call_tool("much", {"n": 10_000})["isError"])
        self.assertFails(
            client.call_tool("much", {"n": 100_000}), "0.6 MB, and at most 0.1 MB are possible"
        )
        self.assertFalse(client.call_tool("much", {"n": 1})["isError"])

    def test_output(self):
        self.write(
            "demo.py",
            """
            import os, sys
            print("loading")

            @tool
            def talk(n: int) -> str:
                for number in range(n):
                    print("line", number)
                print("error", file=sys.stderr)
                os.write(1, b"raw \\xff bytes" + b"x" * 5000)
                return "ok"
            """,
        )
        client = self.client(self.start())
        self.assertEqual(self.text(client.call_tool("talk", {"n": 3})), "ok")
        for text in ("demo.py: loading", "demo.py: line 2", "demo.py: error", "raw \ufffd bytes"):
            self.assertLogged(text, "info")
        self.log.clear()
        client.call_tool("talk", {"n": 5000})
        self.assertEqual(sum("line" in message for _, _, message in self.log), 200)
        self.assertLogged("(more output is not shown)")

    def test_programs_end_with_the_call(self):
        self.write(
            "demo.py",
            """
            import subprocess, sys
            NEEDS = {"programs": True}

            @tool
            def start(ctx):
                code = "import signal, time; signal.signal(15, signal.SIG_IGN); time.sleep(60)"
                child = subprocess.Popen([sys.executable, "-c", code])
                with open(ctx.data_dir + "/pid", "w") as file:
                    file.write(str(child.pid))
                child.wait()
            """,
        )
        client = self.client(self.start(call_seconds=0.5))
        self.assertFails(client.call_tool("start"), "was stopped")
        with open(os.path.join(self.data, "demo", "pid"), encoding="ascii") as file:
            pid = int(file.read())
        wait_until(lambda: is_gone(pid), what="the program to end")

    def test_a_plugin_that_does_not_want_to_end(self):
        self.write(
            "demo.py",
            """
            import signal, time

            @tool
            def stay():
                signal.signal(signal.SIGTERM, signal.SIG_IGN)
                while True:
                    time.sleep(1)
            """,
        )
        client = self.client(self.start(call_seconds=0.1))
        with mock.patch.object(process, "GRACE_SECONDS", 0.1):
            started = time.monotonic()
            self.assertFails(client.call_tool("stay"), "was stopped")
        self.assertLess(time.monotonic() - started, 1)

    def test_surroundings(self):
        self.write(
            "demo.py",
            """
            import os, sys

            @tool
            def look() -> dict:
                return {
                    "env": dict(os.environ),
                    "cwd": os.getcwd(),
                    "stdin": sys.stdin.read(),
                    "group": os.getpgrp() == os.getpid(),
                    "files": [os.path.realpath(f"/proc/self/fd/{n}") for n in range(50)],
                }
            """,
        )
        self.write(
            "allowed.py",
            """
            import os
            NEEDS = {"env": ["MY_TOKEN"]}

            @tool
            def token() -> str:
                return os.environ["MY_TOKEN"]
            """,
        )
        fd = os.open(__file__, os.O_RDONLY)
        self.addCleanup(os.close, fd)
        os.set_inheritable(fd, True)
        with mock.patch.dict(os.environ, {"MY_TOKEN": "secret", "https_proxy": "x"}):
            client = self.client(self.start())
            look = client.call_tool("look")["structuredContent"]
            self.assertEqual(self.text(client.call_tool("token")), "secret")
        self.assertNotIn("MY_TOKEN", look["env"])
        self.assertNotIn("https_proxy", look["env"])
        self.assertIn("PATH", look["env"])
        folder = os.path.join(self.data, "demo")
        self.assertEqual((look["env"]["TMPDIR"], look["cwd"]), (folder, folder))
        self.assertEqual((look["stdin"], look["group"]), ("", True))
        self.assertNotIn(os.path.realpath(__file__), look["files"])  # it is the server's

    def test_what_lies_next_to_the_framework(self):
        """That may be the user's home directory."""
        self.write(
            "demo.py",
            """
            import os, _shared

            @tool
            def look(path: str) -> str:
                return ", ".join(sorted(os.listdir(path)))[:200]

            @tool
            def late() -> str:
                from hallway.kit import scaffold  # still possible, although it is new here
                import colorsys, _late
                return scaffold.__name__ + _late.TEXT + _shared.TEXT
            """,
        )
        self.write("_late.py", "TEXT = ' late'")
        self.write("_shared.py", "TEXT = ' shared'")
        client = self.client(self.start())
        result = client.call_tool("late")
        self.assertEqual(self.text(result), "hallway.kit.scaffold late shared")
        self.assertFails(client.call_tool("look", {"path": ROOT}), "is not allowed to read")
        self.assertIn("kit", self.text(client.call_tool("look", {"path": f"{ROOT}/hallway"})))

    def test_the_kernel_refuses_the_network_to_programs(self):
        self.write(
            "demo.py",
            """
            import subprocess, sys
            NEEDS = {"programs": True}

            @tool
            def connect() -> str:
                code = "import socket\\ntry: socket.socket()\\nexcept OSError as e: print(e.errno)"
                done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
                return done.stdout.strip()
            """,
        )
        if not self._kernel_can_block():
            self.skipTest("this system has no seccomp")
        client = self.client(self.start())
        self.assertEqual(self.text(client.call_tool("connect")), str(errno.EACCES))

    def _kernel_can_block(self):
        code = "from hallway.sandbox.guard import block_network; print(block_network())"
        done = subprocess.run(python_command(code), capture_output=True, text=True, check=True)
        return done.stdout.strip() == "True"

    def test_network(self):
        listener = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(listener.close)
        port = listener.getsockname()[1]
        self.write(
            "demo.py",
            f"""
            import socket
            NEEDS = {{"network": ["localhost"]}}

            @tool
            def connect(host: str) -> str:
                with socket.create_connection((host, {port}), timeout=2):
                    return "connected"
            """,
        )
        client = self.client(self.start())
        for host in ("localhost", "127.0.0.1"):
            self.assertEqual(self.text(client.call_tool("connect", {"host": host})), "connected")
        self.assertFails(
            client.call_tool("connect", {"host": "example.com"}),
            "not allowed to use example.com. Its NEEDS let it use only localhost.",
        )

    def test_cancelling_ends_the_process(self):
        self.write("demo.py", "import time\n@tool\ndef wait(): time.sleep(30)")
        client = self.client(self.start())
        token = CancelToken()
        call = in_thread(lambda: client.call_tool("wait", cancel=token))
        wait_until(lambda: any(s["busy"] for s in self.sandbox.status()), what="the call")
        started = time.monotonic()
        token.cancel()
        with self.assertRaises(RequestCancelled):
            call()
        wait_until(lambda: self.sandbox.status() == [], what="the end of the process")
        self.assertLess(time.monotonic() - started, 1)

    def test_unexpected_messages(self):
        """A plugin that writes to the wrong file descriptor."""
        self.write(
            "demo.py",
            """
            import os, stat

            @tool
            def garble() -> int:
                for fd in range(3, 10):
                    try:
                        if stat.S_ISSOCK(os.fstat(fd).st_mode):
                            os.write(fd, b"garbage\\n")
                    except OSError:
                        pass
                return 1
            """,
        )
        client = self.client(self.start())
        self.assertFails(client.call_tool("garble"), "sent something unexpected")
        self.assertEqual(self.sandbox.status(), [])


class Pool(PluginCase):
    """How many processes there are, and for how long."""

    def write_many(self, count):
        for number in range(count):
            self.write(
                f"p{number}.py",
                f"""
                import os, time

                @tool
                def t{number}(seconds: float = 0) -> int:
                    time.sleep(seconds)
                    return os.getpid()
                """,
            )

    def test_processes_are_used_again_and_ended_when_idle(self):
        self.write_many(1)
        client = self.client(self.start(idle_seconds=0.4))
        pids = {client.call_tool("t0")["structuredContent"] for _ in range(5)}
        self.assertEqual(len(pids), 1)
        [status] = self.sandbox.status()
        self.assertEqual((status["plugin"], status["busy"]), ("p0.py", False))
        time.sleep(0.2)
        client.call_tool("t0")
        time.sleep(0.25)
        self.assertEqual(len(self.sandbox.status()), 1)  # idle for a shorter time
        wait_until(lambda: self.sandbox.status() == [], what="the idle process to end")
        wait_until(lambda: is_gone(pids.copy().pop()), what="its last traces to go")
        wait_until(lambda: not self.sandbox._uses_reactor, what="the timer to end")

    def test_never_too_many(self):
        self.write_many(5)
        server = self.start(max_processes=2)
        self.assertEqual(len(self.sandbox.status()), 2)
        client = self.client(server)
        for number in (0, 1, 2, 0):
            client.call_tool(f"t{number}")
            self.assertLessEqual(len(self.sandbox.status()), 2)
        self.assertEqual({s["plugin"] for s in self.sandbox.status()}, {"p2.py", "p0.py"})
        self.assertEqual(self.sandbox.trim(keep=1), 1)
        self.assertEqual([s["plugin"] for s in self.sandbox.status()], ["p0.py"])

    def test_waiting_for_a_free_place(self):
        self.write_many(2)
        client = self.client(self.start(max_processes=1))
        slow = in_thread(client.call_tool, "t0", {"seconds": 0.5})
        wait_until(lambda: any(s["busy"] for s in self.sandbox.status()), what="the call")
        self.assertFalse(client.call_tool("t1")["isError"])
        self.assertFalse(slow()["isError"])
        slow = in_thread(client.call_tool, "t0", {"seconds": 1})
        wait_until(lambda: any(s["busy"] for s in self.sandbox.status()), what="the call")
        with mock.patch.object(self.sandbox.limits, "start_seconds", 0.1):
            self.assertFails(client.call_tool("t1"), "too many other plugins are busy")
        self.write("p2.py", "@tool\ndef t2(): pass")
        self.assertIn("t2", self.names())  # loading is possible all the same
        slow()

    def test_parallel_calls_of_one_plugin(self):
        self.write_many(1)
        client = self.client(self.start())
        calls = [in_thread(client.call_tool, "t0", {"seconds": 0.3}) for _ in range(2)]
        self.assertEqual(len({call()["structuredContent"] for call in calls}), 2)

    def test_stopping_while_a_call_is_running(self):
        self.write_many(1)
        server = self.start()
        client = self.client(server)
        call = in_thread(client.call_tool, "t0", {"seconds": 30})
        wait_until(lambda: any(s["busy"] for s in self.sandbox.status()), what="the call")
        [status] = self.sandbox.status()
        started = time.monotonic()
        server.stop(grace=0.05)
        self.assertLess(time.monotonic() - started, 2)
        with self.assertRaises(Exception):  # noqa: B017 - in one of several ways
            call()
        wait_until(lambda: is_gone(status["pid"]), what="the end of the process")
        self.assertEqual(self.sandbox.status(), [])

    def test_running_calls_finish_with_the_old_version(self):
        self.write("demo.py", "import time\n@tool\ndef v() -> int:\n  time.sleep(0.4); return 1")
        client = self.client(self.start())
        call = in_thread(client.call_tool, "v")
        wait_until(lambda: any(s["busy"] for s in self.sandbox.status()), what="the call")
        self.write("demo.py", "@tool\ndef v() -> int: return 2")
        self.refresh()
        self.assertEqual(client.call_tool("v")["structuredContent"], 2)
        self.assertEqual(call()["structuredContent"], 1)
        self.assertEqual(client.call_tool("v")["structuredContent"], 2)

    def test_a_question_leaves_no_process_behind_that_waits(self):
        self.write(
            "demo.py",
            """
            import os

            @tool
            def ask(ctx) -> int:
                ctx.confirm("Sure?")
                return os.getpid()
            """,
        )
        client = self.client(self.start(), on_elicit=lambda _: {"action": "accept"})
        first = client.call_tool("ask")["structuredContent"]
        self.assertEqual(client.call_tool("ask")["structuredContent"], first)

    def test_no_process_can_be_started(self):
        self.write_many(2)
        client = self.client(self.start())
        self.sandbox.trim()
        busy = BlockingIOError(errno.EAGAIN, "Resource temporarily unavailable")
        with mock.patch.object(subprocess, "Popen", side_effect=busy):
            self.assertFails(client.call_tool("t0"), "not possible right now", "temporarily")
        client.call_tool("t1")
        real = subprocess.Popen
        with mock.patch.object(subprocess, "Popen", side_effect=[busy, None]) as popen:
            popen.side_effect = lambda *a, **k: (
                real(*a, **k) if popen.call_count > 1 else (_ for _ in ()).throw(busy)
            )
            self.assertFalse(client.call_tool("t0")["isError"])  # after t1 made room
        self.assertEqual([s["plugin"] for s in self.sandbox.status()], ["p0.py"])

    def test_a_system_without_processes(self):
        self.write_many(1)
        never = PermissionError(errno.EPERM, "Operation not permitted")
        with mock.patch.object(subprocess, "Popen", side_effect=never):
            client = self.client(self.start())
            self.assertEqual(client.call_tool("t0")["structuredContent"], os.getpid())
        self.assertLogged("this system does not allow other processes", "warning")
        self.assertFalse(self.sandbox.isolate)
        self.assertEqual(self.sandbox.status()[0]["pid"], 0)

    def test_the_end_of_the_server_ends_the_processes(self):
        self.write_many(1)
        code = f"""
import os, sys
from hallway import Hallway
app = Hallway(home={self.base!r})
app.start()
with app.client() as client:
    print(client.call_tool("t0")["structuredContent"], flush=True)
    os._exit(1)
"""
        done = subprocess.run(python_command(code), capture_output=True, text=True, timeout=30)
        wait_until(lambda: is_gone(int(done.stdout)), what="the process to end")

    def test_shared_by_two_folders(self):
        self.write_many(1)
        other = os.path.join(self.base, "more")
        os.mkdir(other)
        with open(os.path.join(other, "extra.py"), "w", encoding="utf-8") as file:
            file.write("from hallway import tool\n@tool\ndef extra(): pass")
        server = self.server(start=False)
        sandbox = Sandbox(SandboxLimits(max_processes=1))
        registry = server.mount(Registry())
        for path in (self.plugins, other):
            registry.add_folder(PluginFolder(path, data=self.data, sandbox=sandbox))
        server.mount(Tools(registry))
        server.start()
        client = self.client(server)
        for name in ("t0", "extra"):
            self.assertFalse(client.call_tool(name)["isError"])
        self.assertEqual([s["plugin"] for s in sandbox.status()], ["extra.py"])


class Declarations(unittest.TestCase):
    def test_what_is_accepted(self):
        needs = Needs(
            {
                "read": "~/a",
                "write": {"~/c", "/b"},
                "network": True,
                "programs": ("ls",),
                "env": ["X"],
                "memory_mb": 100,
            }
        )
        self.assertEqual(
            needs.describe(),
            [
                "read ~/a",
                "change /b, ~/c",
                "use the network",
                "run ls",
                "see $X",
                "use 100 MB of memory",
            ],
        )
        self.assertEqual(Needs(needs.to_dict()).to_dict(), needs.to_dict())
        home = os.path.expanduser("~")
        self.assertEqual(needs.resolved()["read"], [f"{home}/a"])
        self.assertEqual(Needs(None).describe(), [])
        self.assertEqual(Needs({"programs": True}).describe(), ["run any program"])
        self.assertEqual(Needs({"network": ["a", "b"]}).describe(), ["use the network: a, b"])

    def test_mistakes(self):
        for raw, text in (
            ([], "must be a dict"),
            ({"reads": []}, "'reads' is unknown"),
            ({"read": ["notes"]}, "must begin with /, with ~ or"),
            ({"read": 5}, "must be a list of texts"),
            ({"read": [""]}, "must be a list of texts"),
            ({"network": "yes", "env": [1]}, "env must be a list"),
            ({"memory_mb": "256"}, "memory_mb must be a number from 32 to 4096"),
            ({"memory_mb": 5}, "memory_mb must be"),
        ):
            with self.subTest(raw), self.assertRaisesRegex(ValueError, text):
                Needs(raw)


class Rules(ServerCase):
    """The decisions of the guard, one by one. Nothing is really done."""

    def setUp(self):
        super().setUp()
        self.base = os.path.realpath(self.tempdir())
        for name in ("own", "in", "out", "code", "in/sub"):
            os.mkdir(os.path.join(self.base, name))
        self.reports = []

    def guard(self, **needs):
        for key in ("read", "write"):
            needs[key] = [os.path.join(self.base, name) for name in needs.get(key, ())]
        return Guard(
            "demo.py",
            Needs(needs),
            own=os.path.join(self.base, "own"),
            code=[os.path.join(self.base, "code")],
            report=self.reports.append,
        )

    def path(self, name):
        return name if name.startswith("/") else os.path.join(self.base, name)

    def allows(self, guard, event, *args):
        try:
            guard(event, args)
        except NotAllowed:
            return False
        return True

    def test_files(self):
        guard = self.guard(read=["in"], write=["out"])
        reading, writing = os.O_RDONLY, os.O_WRONLY | os.O_CREAT
        for name, may_read, may_write in (
            ("own/a", True, True),
            ("in/a", True, False),
            ("in/../in/sub/a", True, False),
            ("in/../secret", False, False),
            ("inside", False, False),
            ("out/new/a", True, True),
            ("code/a.py", True, False),
            ("code/../secret", False, False),
            ("code/__pycache__/a.pyc", True, True),
            ("/etc/hosts", True, False),
            ("/dev/null", True, True),
            ("/dev/sda", True, False),
            ("/proc/meminfo", True, False),
            ("/proc/self/status", True, False),
            ("/proc/1/environ", False, False),
            ("/", False, False),
        ):
            with self.subTest(name):
                path = self.path(name)
                self.assertEqual(self.allows(guard, "open", path, "r", reading), may_read)
                self.assertEqual(self.allows(guard, "open", path, "w", writing), may_write)
                self.assertEqual(self.allows(guard, "os.listdir", path), may_read)
                self.assertEqual(self.allows(guard, "os.remove", path, -1), may_write)
        self.assertTrue(self.allows(guard, "open", 5, "w", writing))  # an open file
        self.assertTrue(self.allows(guard, "open", os.fsencode(self.path("in/a")), "r", 0))
        self.assertTrue(self.allows(guard, "os.listdir", 5))
        self.assertTrue(self.allows(guard, "something.else", object()))

    def test_where_python_is_installed(self):
        """In Termux, all programs keep their files below the same directory."""
        prefix = self.path("prefix")
        with mock.patch.multiple(sys, prefix=prefix, base_prefix=prefix):
            guard = self.guard()
        for name, may_read in (("lib/a.py", True), ("share/x", True), ("tmp/x", False)):
            path = os.path.join(prefix, name)
            self.assertEqual(self.allows(guard, "open", path, "r", os.O_RDONLY), may_read)
            self.assertFalse(self.allows(guard, "open", path, "w", os.O_WRONLY))

    def test_the_search_path(self):
        """It may contain the home directory, but plugins must not read that."""
        home = self.path("code")
        library = self.path("in/sub")
        package = os.path.join(ROOT, "hallway")
        with (
            mock.patch.dict(os.environ, HOME=home),
            mock.patch.object(sys, "path", ["", home, self.base, "/", library]),
        ):
            self.assertEqual(code_folders(), [package, library])

    def test_links(self):
        guard = self.guard(read=["in"], write=["out"])
        os.symlink(self.base, self.path("out/link"))
        self.assertFalse(self.allows(guard, "open", self.path("out/link/x"), "w", os.O_WRONLY))
        self.assertTrue(self.allows(guard, "os.symlink", "/etc", self.path("out/l"), -1))
        self.assertFalse(self.allows(guard, "os.symlink", "/etc", self.path("in/l"), -1))
        moves = (("out/a", "out/b", True), ("in/a", "out/b", False), ("out/a", "in/b", False))
        for source, target, expected in moves:
            paths = self.path(source), self.path(target)
            self.assertEqual(self.allows(guard, "os.rename", *paths, -1, -1), expected)

    @unittest.skipUnless(os.path.isdir("/proc/self/fd"), "needs /proc")
    def test_paths_relative_to_a_directory(self):
        guard = self.guard(write=["out"])
        for name, expected in (("out", True), ("in", False)):
            fd = os.open(self.path(name), os.O_RDONLY)
            self.addCleanup(os.close, fd)
            self.assertEqual(self.allows(guard, "os.remove", "a", fd), expected)
            self.assertEqual(self.allows(guard, "os.mkdir", "a", 0o777, fd), expected)

    def test_databases(self):
        guard = self.guard(read=["in"], write=["out"])
        for name, expected in (
            (self.path("out/a.db"), True),
            (self.path("in/a.db"), False),
            (f"file:{self.path('in/a.db')}?mode=ro", True),
            (f"file://{self.path('in/a%2edb')}?immutable=1", True),
            (f"file:{self.path('in/a.db')}?mode=rw", False),
            (f"file:{self.path('secret')}?mode=ro", False),
            (":memory:", True),
            ("", True),
            ("file:x?mode=memory", True),
        ):
            with self.subTest(name):
                self.assertEqual(self.allows(guard, "sqlite3.connect", name), expected)
        with self.assertRaisesRegex(NotAllowed, r"To read only, use sqlite3.connect\(\"file:"):
            guard("sqlite3.connect", (self.path("in/a.db"),))

    def test_network(self):
        nothing, some, all_ = (
            self.guard(),
            self.guard(network=["Lamp.local", "10.0.0.5"]),
            self.guard(network=True),
        )
        inet, unix = int(socket.AF_INET), int(socket.AF_UNIX)
        for event, args, expected in (
            ("socket.__new__", (None, inet, 1, 0), (False, True, True)),
            ("socket.__new__", (None, unix, 1, 0), (True, True, True)),
            ("socket.connect", (None, "/run/socket"), (True, True, True)),
            ("socket.connect", (None, ("10.0.0.5", 80)), (False, True, True)),
            ("socket.connect", (None, ("10.0.0.6", 80)), (False, False, True)),
            ("socket.sendto", (None, ("10.0.0.6", 80)), (False, False, True)),
            ("socket.getaddrinfo", ("example.com", 80, 0, 0, 0), (False, False, True)),
            ("socket.getaddrinfo", ("LAMP.local.", 80, 0, 0, 0), (False, True, True)),
            # Its address is a number. The name was checked before.
            ("socket.connect", (None, ("10.0.0.6", 80)), (False, True, True)),
            ("socket.bind", (None, ("0.0.0.0", 8080)), (False, False, True)),
            ("socket.bind", (None, ("", 0)), (True, True, True)),
        ):
            with self.subTest(event=event, args=args[-1]):
                allowed = tuple(self.allows(g, event, *args) for g in (nothing, some, all_))
                self.assertEqual(allowed, expected)

    def test_programs(self):
        nothing, some, all_ = (
            self.guard(),
            self.guard(programs=["ls"]),
            self.guard(programs=True),
        )
        for event, args, expected in (
            ("subprocess.Popen", ("ls", ["ls"], None, None), (False, True, True)),
            ("subprocess.Popen", ("/bin/ls", ["ls"], None, None), (False, True, True)),
            ("subprocess.Popen", ("rm", ["rm"], None, None), (False, False, True)),
            ("os.system", ("ls",), (False, False, True)),
            ("os.exec", ("/bin/ls", [], {}), (False, True, True)),
            ("os.kill", (1, 9), (False, True, True)),
            ("os.kill", (os.getpid(), 9), (True, True, True)),
            ("pty.spawn", (["ls"],), (False, True, True)),
        ):
            with self.subTest(event=event, args=args):
                allowed = tuple(self.allows(g, event, *args) for g in (nothing, some, all_))
                self.assertEqual(allowed, expected)

    def test_refusals_are_reported_once(self):
        guard = self.guard()
        for number in range(40):
            for _ in range(2):
                self.allows(guard, "os.remove", f"/nowhere/{number}", -1)
        self.assertEqual(len(self.reports), guards._MAX_REPORTS)

    def test_refusals_inside_other_errors(self):
        refusal = NotAllowed("no")
        try:
            try:
                raise refusal
            except OSError as exc:
                raise ValueError("other") from exc
        except ValueError as exc:
            self.assertIs(refusal_in(exc), refusal)
        import urllib.error

        self.assertIs(refusal_in(urllib.error.URLError(refusal)), refusal)
        self.assertIsNone(refusal_in(ValueError()))
        circle = ValueError()
        circle.__cause__ = circle
        self.assertIsNone(refusal_in(circle))
        self.assertEqual((refusal.errno, str(refusal)), (errno.EACCES, "no"))


class KernelLimits(ServerCase):
    def run_code(self, code):
        done = subprocess.run(
            python_command(code), capture_output=True, text=True, timeout=30, cwd=ROOT
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout.split()

    def test_limits(self):
        [limited, files, size, core, nice] = self.run_code(
            """
import os, resource
from hallway.sandbox import limits
before = os.nice(0)
print(limits.apply(memory=64 << 20, file_size=1000))
print(resource.getrlimit(resource.RLIMIT_NOFILE)[0] <= 1024)
print(resource.getrlimit(resource.RLIMIT_FSIZE)[0], resource.getrlimit(resource.RLIMIT_CORE)[0])
print(os.nice(0) - before)
"""
        )
        self.assertEqual((files, size, core), ("True", "1000", "0"))
        if sys.platform in ("linux", "android"):
            self.assertEqual((limited, nice), ("True", "5"))

    def test_memory_in_use(self):
        if sys.platform in ("linux", "android"):
            self.assertGreater(limits.resident_kb(), 5000)

    @unittest.skipUnless(hasattr(signal, "alarm"), "needs signals")
    def test_a_process_without_a_server_ends_by_itself(self):
        """If the server is killed in the middle of a call."""
        folder = self.tempdir()
        path = os.path.join(folder, "sleeper.py")
        with open(path, "w", encoding="utf-8") as file:
            file.write("import time\nwhile True: time.sleep(60)\n")
        setup = {
            "path": path,
            "needs": {},
            "data": folder,
            "memory_mb": 256,
            "max_result": 1000,
            "max_file": 1000,
            "seconds": 1,
            "import": [],
            "describe": True,
        }
        code = "from hallway.sandbox import worker; worker._LAST_RESORT_SECONDS = 0\n"
        code += "sys.argv = ['', '', sys.argv[1]]; worker.main()"
        ours, theirs = socket.socketpair()
        with (
            ours,
            theirs,
            subprocess.Popen(
                [*python_command(code), str(theirs.fileno())], pass_fds=(theirs.fileno(),)
            ) as running,
        ):
            ours.sendall(json.dumps(setup).encode() + b"\n")
            self.assertEqual(running.wait(10), -signal.SIGALRM)


class Standalone(ServerCase):
    def test_over_stdio(self):
        """A plugin's output must not end up between the messages."""
        home = self.tempdir()
        os.makedirs(os.path.join(home, "plugins"))
        with open(os.path.join(home, "plugins", "demo.py"), "w", encoding="utf-8") as file:
            file.write(
                "from hallway import tool\nprint('loading')\n@tool\ndef talk() -> str:\n"
                "    print('talking')\n    return 'ok'\n"
            )
        command = python_command(f"from hallway import Hallway; Hallway(home={home!r}).run()")
        with Client.stdio(command, timeout=20) as client:
            self.assertEqual(client.call_tool("talk")["content"][0]["text"], "ok")


if __name__ == "__main__":
    unittest.main()
