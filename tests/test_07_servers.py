"""Stage 7: other MCP servers that are plugged into this one."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import textwrap
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from hallway import Client, ConfigError, Hallway, UnixTransport
from hallway.connectors import foreign, relay
from hallway.connectors.mcp import McpServer
from hallway.errors import HallwayError, RequestCancelled, RpcError
from hallway.protocol import versions
from hallway.protocol.jsonrpc import MISSING_CLIENT_CAPABILITY
from hallway.registry.definitions import PROMPT, RESOURCE, TOOL, DefinitionError
from hallway.server.cancel import CancelToken

from .support import ROOT, TOKEN, in_thread, python_command, wait_until
from .test_05_chains import FakeModel
from .test_07_connectors import ConnectorCase

#: A server that offers a bit of everything.
OTHER = f'''
import sys, time
sys.path.insert(0, {ROOT!r})
from hallway import Hallway, Context, Link, tool

app = Hallway("other", "2.0", governor=False, resource_tools=False, calls_per_minute=0)
count = 0

@app.tool(read_only=True)
def add(a: int, b: int) -> int:
    """Adds two numbers."""
    return a + b

@app.tool
def ask_name(ctx: Context) -> str:
    """Asks who you are."""
    name = (ctx.ask("What is your name?", name=str) or {{"name": "nobody"}})["name"]
    colour = (ctx.ask(f"Which colour, {{name}}?", colour=str) or {{"colour": "none"}})["colour"]
    return f"{{name}} likes {{colour}}."

@app.tool
def think(question: str, ctx: Context) -> str:
    """Asks the language model."""
    return "It says: " + ctx.sample(question)

@app.tool
def slow(seconds: float, ctx: Context) -> str:
    """Takes a while."""
    end = time.monotonic() + seconds
    step = 0
    while time.monotonic() < end:
        step += 1
        ctx.progress(step, 100, f"step {{step}}")
        time.sleep(0.02)
    return "done"

@app.tool
def fails() -> str:
    """Always fails."""
    raise ValueError("no way")

@app.tool
def count_up():
    """Counts, and mentions the counter."""
    global count
    count += 1
    app.resources.updated("counter://now")
    return [f"It is {{count}} now.", Link("counter://now", name="now")]

@app.tool
def grow() -> str:
    """Adds another tool."""
    def extra() -> str:
        """An extra tool."""
        return "extra!"
    app.tools.add(tool(extra))
    return "There is one more."

@app.resource("counter://now")
def counter() -> str:
    """The counter."""
    return str(count)

@app.resource("room://{{name}}/state", choices={{"name": ["kitchen", "bath"]}})
def room(name: str) -> dict:
    """The state of a room."""
    return {{"room": name, "on": True}}

@app.prompt
def greet(name: str, tone: str = "friendly") -> str:
    """Greets somebody."""
    return f"Say hello to {{name}} in a {{tone}} way."

@app.prompt
def quiz(ctx: Context) -> str:
    """Asks first."""
    topic = (ctx.ask("Which topic?", topic=str) or {{"topic": "nothing"}})["topic"]
    return f"Ask me something about {{topic}}."

if __name__ == "__main__":
    app.run()
'''

ANSWERS = {"What is your name?": "Ada", "Which colour, Ada?": "green", "Which topic?": "birds"}


def elicit(params):
    [field] = params["requestedSchema"]["properties"]
    return {"action": "accept", "content": {field: ANSWERS[params["message"]]}}


def sample(params):
    return {
        "role": "assistant",
        "model": "pretended",
        "content": {"type": "text", "text": "42"},
        "stopReason": "endTurn",
    }


class ServersCase(ConnectorCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # The version of the protocol must not depend on where the tests run.
        cls.command = [sys.executable, "-c", OTHER]

    def plugged(self, name="other", **settings):
        """The application, and the connector. Its tools are known already."""
        app = self.app()
        plugged = app.connectors.plug(name, {"command": self.command, **settings})
        app.connectors.refresh(name)
        return app, plugged

    def process(self, app, name="other"):
        return app.connectors.status()[name].get("facts", {}).get("process")

    def state(self, app, name="other"):
        return app.connectors.status()[name]["state"]


class PassingOn(ServersCase):
    """Whatever the two sides speak, everything must arrive."""

    def check(self, theirs, ours):
        app, _ = self.plugged(protocol=theirs)
        changes = []
        client = self.ask(
            app,
            protocol=ours,
            on_elicit=elicit,
            on_sample=sample,
            on_change=lambda method, params: changes.append(method),
        )
        tools = {each["name"]: each for each in client.list_tools()}
        self.assertEqual(len(tools), 7)
        self.assertEqual(tools["other_add"]["description"], "Adds two numbers.")
        self.assertTrue(tools["other_add"]["annotations"]["readOnlyHint"])
        # -- results, mistakes and failures
        result = client.call_tool("other_add", {"a": 2, "b": 3})
        self.assertEqual(result["content"], [{"type": "text", "text": "5"}])
        if theirs == ours == "auto":  # an old one only knows objects
            self.assertEqual(result["structuredContent"], 5)
        self.assertIn("a: expected integer", self.complaint(client, "other_add", a="x", b=3))
        self.assertIn("no way", self.complaint(client, "other_fails"))
        # -- questions to the user and to the model
        self.assertEqual(self.text(client, "other_ask_name"), "Ada likes green.")
        self.assertEqual(self.text(client, "other_think", question="6*7?"), "It says: 42")
        steps = []
        client.call_tool(
            "other_slow", {"seconds": 0.1}, on_progress=lambda *what: steps.append(what)
        )
        self.assertEqual(steps[0], (1, 100, "step 1"))
        # -- resources
        [first, link] = client.call_tool("other_count_up", {})["content"]
        self.assertEqual((first["text"], link["uri"]), ("It is 1 now.", "counter://now"))
        self.assertEqual(client.list_resources()[0]["uri"], "counter://now")
        self.assertEqual(client.read_resource("counter://now")[0]["text"], "1")
        [contents] = client.read_resource("room://bath/state")
        self.assertEqual(json.loads(contents["text"]), {"room": "bath", "on": True})
        with self.assertRaisesRegex(Exception, "There is no room://bath/nothing"):
            client.read_resource("room://bath/nothing")
        [template] = client.list_resource_templates()
        self.assertEqual(template["uriTemplate"], "room://{name}/state")
        reference = {"type": "ref/resource", "uri": "room://{name}/state"}
        self.assertEqual(client.complete(reference, "name", "k"), ["kitchen"])
        # -- prompts
        self.assertEqual(
            [each["name"] for each in client.list_prompts()], ["other_greet", "other_quiz"]
        )
        [message] = client.get_prompt("other_greet", {"name": "Bob"})["messages"]
        self.assertEqual(message["content"]["text"], "Say hello to Bob in a friendly way.")
        [message] = client.get_prompt("other_quiz")["messages"]
        self.assertEqual(message["content"]["text"], "Ask me something about birds.")
        # -- something new
        self.text(client, "other_grow")
        wait_until(lambda: "other_extra" in self.names(client), what="the new tool")
        self.assertEqual(self.text(client, "other_extra"), "extra!")
        if ours == "legacy":
            self.assertIn("notifications/tools/list_changed", changes)
        status = app.connectors.status()["other"]
        self.assertEqual(status["facts"]["server"], "other 2.0")
        self.assertNothingLoggedAbove()

    def test_modern_and_modern(self):
        self.check("auto", "auto")

    def test_modern_and_legacy(self):
        self.check("auto", "legacy")

    def test_legacy_and_modern(self):
        self.check("legacy", "auto")

    def test_legacy_and_legacy(self):
        self.check("legacy", "legacy")

    def test_progress_before_anybody_waits(self):
        app, _ = self.plugged(protocol="legacy")
        wait_for = relay._Errand.wait_for
        steps = []

        def late(errand, request):
            time.sleep(0.2)
            return wait_for(errand, request)

        client = self.ask(app, on_elicit=elicit)
        with mock.patch.object(relay._Errand, "wait_for", late):
            client.call_tool(
                "other_slow", {"seconds": 0.05}, on_progress=lambda *what: steps.append(what[0])
            )
        self.assertEqual(steps[0], 1)

    def test_what_changes_while_it_is_opened(self):
        """Its lists are read again, whether it reports changes by itself or not."""
        listing = McpServer._listing
        for protocol in ("auto", "legacy"):
            grown = []

            def slowly(server, client, grown=grown):
                found = listing(server, client)
                if not grown:
                    grown.append(client.call_tool("grow", {}))
                return found

            app = self.app()
            with self.subTest(protocol), mock.patch.object(McpServer, "_listing", slowly):
                app.connectors.plug("other", {"command": self.command, "protocol": protocol})
                client = self.ask(app)
                wait_until(lambda: "other_extra" in self.names(client), what="the new tool")
            app.stop()

    def test_a_change_after_every_look(self):
        """Some servers are made like that. They must not keep the phone busy."""
        looks = []

        def listing(server, _):
            looks.append(time.monotonic())
            server._notified("notifications/tools/list_changed", {})
            return []

        with (
            mock.patch.object(McpServer, "_listing", listing),
            mock.patch("hallway.connectors.mcp._RENEW_SECONDS", 0.2),
        ):
            app, _ = self.plugged()
            time.sleep(0.7)
            app.stop()
        self.assertIn(len(looks), range(3, 7))

    def test_a_client_that_cannot_be_asked(self):
        for theirs in ("auto", "legacy"):
            with self.subTest(theirs):
                app, _ = self.plugged(protocol=theirs)
                client = self.ask(app)
                for tool, arguments, problem in (
                    ("ask_name", {}, "cannot"),
                    ("think", {"question": "?"}, "language model|cannot"),
                ):
                    try:
                        found = self.complaint(client, f"other_{tool}", **arguments)
                    except RpcError as exc:  # a modern client can be told what is missing
                        self.assertEqual(exc.code, MISSING_CLIENT_CAPABILITY)
                        found = exc.message
                    self.assertRegex(found, problem)
                self.assertEqual(self.text(client, "other_add", a=1, b=1), "2")

    def test_our_own_model_answers(self):
        """The client does not need one then."""
        model = FakeModel()
        self.addCleanup(model.stop)
        model.answers = ["Twelve"]
        for theirs in ("auto", "legacy"):
            with self.subTest(theirs):
                app, _ = self.plugged(protocol=theirs)
                app.use_model(model.url)
                client = self.ask(app)
                self.assertEqual(self.text(client, "other_think", question="?"), "It says: Twelve")

    def test_several_questions_at_the_same_time(self):
        """An old server does not say to which call its question belongs."""
        app, _ = self.plugged(protocol="legacy")
        client = self.ask(app, on_elicit=elicit)
        slow = in_thread(lambda: client.call_tool("other_slow", {"seconds": 0.5}))
        time.sleep(0.15)
        self.assertIn("Several calls are running", self.complaint(client, "other_ask_name"))
        slow()
        self.assertEqual(self.text(client, "other_ask_name"), "Ada likes green.")

    def test_nobody_comes_back_with_an_answer(self):
        with mock.patch.object(relay, "PARK_SECONDS", 0.1):
            app, plugged = self.plugged(protocol="legacy")
            client = self.ask(app)
            seen = []

            def leave(result):
                seen.append((result["resultType"], plugged.is_needed()))
                raise KeyError

            with self.assertRaises(KeyError):
                client.request(
                    "tools/call",
                    {"name": "other_ask_name", "arguments": {}},
                    on_input=leave,
                    capabilities={"elicitation": {"form": {}}},
                )
            self.assertEqual(seen, [("input_required", True)])
            wait_until(lambda: not plugged.is_needed(), what="the end of the patience")
            wait_until(lambda: not plugged._relay._errands, what="the end of the call")


class Life(ServersCase):
    def test_only_open_while_it_is_used(self):
        for ours in ("auto", "legacy"):
            with self.subTest(ours):
                app, _ = self.plugged(idle_seconds=0.15)
                news = []
                client = self.ask(app, protocol=ours, on_change=lambda *what: news.append(what))
                wait_until(lambda: self.state(app) == "ready", what="its end")
                self.assertEqual(len(self.names(client)), 7)
                if ours == "auto":
                    subscription = client.listen(
                        uris=["counter://now"], on_event=lambda *what: news.append(what)
                    )
                else:
                    client.request("resources/subscribe", {"uri": "counter://now"})
                wait_until(lambda: self.state(app) == "open", what="somebody to listen")
                time.sleep(0.4)
                self.assertEqual(self.state(app), "open")
                self.text(client, "other_count_up")
                wait_until(
                    lambda: any(params.get("uri") == "counter://now" for _, params in news),
                    what="the news",
                )
                if ours == "auto":
                    subscription.close()
                else:
                    client.request("resources/unsubscribe", {"uri": "counter://now"})
                wait_until(lambda: self.state(app) == "ready", what="its end")

    def test_a_program_that_is_killed(self):
        for theirs in ("auto", "legacy"):
            with self.subTest(theirs):
                app, _ = self.plugged(protocol=theirs)
                client = self.ask(app)
                before = self.process(app)
                os.kill(before, signal.SIGKILL)
                self.assertEqual(self.text(client, "other_add", a=1, b=1), "2")
                self.assertNotEqual(self.process(app), before)
                call = in_thread(lambda: self.complaint(client, "other_slow", seconds=20))
                time.sleep(0.2)
                os.kill(self.process(app), signal.SIGKILL)
                self.assertIn("the program was ended by signal 9", call())
                self.assertEqual(self.text(client, "other_add", a=1, b=2), "3")

    def test_killed_while_somebody_listens(self):
        with mock.patch("hallway.connectors.manager._PAUSE_SECONDS", 0.05):
            app, _ = self.plugged()
            client = self.ask(app)
            news = []
            subscription = client.listen(
                uris=["counter://now"], on_event=lambda *what: news.append(what)
            )
            self.addCleanup(subscription.close)
            wait_until(lambda: self.state(app) == "open", what="somebody to listen")
            before = self.process(app)
            os.kill(before, signal.SIGKILL)
            wait_until(
                lambda: self.state(app) == "open" and self.process(app) != before,
                what="another process",
            )
            time.sleep(0.1)
            self.text(client, "other_count_up")
            wait_until(lambda: news, what="the news")

    def test_many_calls_and_cancelling(self):
        app, _ = self.plugged()
        client = self.ask(app)
        started = time.monotonic()
        calls = [in_thread(lambda: self.text(client, "other_slow", seconds=0.3)) for _ in range(4)]
        self.assertEqual([call() for call in calls], ["done"] * 4)
        self.assertLess(time.monotonic() - started, 1.1)
        token = CancelToken()
        timer = threading.Timer(0.1, token.cancel, ("no longer needed",))
        timer.start()
        started = time.monotonic()
        with self.assertRaises(RequestCancelled):
            client.call_tool("other_slow", {"seconds": 20}, cancel=token)
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(self.text(client, "other_add", a=1, b=2), "3")

    def test_a_time_limit(self):
        app, _ = self.plugged(timeout=0.2)
        self.assertIn("0.2", self.complaint(self.ask(app), "other_slow", seconds=20))

    def test_it_remembers_what_worked(self):
        """An old server is asked in the old way first the next time."""
        app, plugged = self.plugged(protocol="legacy", idle_seconds=0.05)
        self.assertEqual(plugged.notes["era"], versions.LEGACY)
        app, plugged = self.plugged()
        self.assertEqual(plugged.notes["era"], versions.MODERN)
        plugged.notes["era"] = versions.LEGACY
        app.connectors.refresh("other")
        self.assertEqual(app.connectors.status()["other"]["facts"]["protocol"][:4], "2025")


class Circles(ServersCase):
    def home(self, name, **connectors):
        folder = os.path.join(self.tempdir(), name)
        os.makedirs(os.path.join(folder, "plugins"))
        with open(os.path.join(folder, "plugins", f"{name}.py"), "w") as file:
            file.write(
                textwrap.dedent(f'''
                    from hallway import tool
                    @tool
                    def hello_{name}() -> str:
                        """Says hello."""
                        return "hello from {name}"
                ''')
            )
        self.plug_in(folder, **connectors)
        return folder

    def plug_in(self, folder, **homes):
        connectors = {name: {"command": self.serve(home)} for name, home in homes.items()}
        settings = {"builtin": False, "resource_tools": False, "connectors": connectors}
        with open(os.path.join(folder, "config.json"), "w") as file:
            json.dump(settings, file)

    def serve(self, home):
        return [sys.executable, os.path.join(ROOT, "hallway"), "serve", "--home", home]

    def client_of(self, home):
        client = Client.stdio(self.serve(home), stderr=subprocess.DEVNULL).connect()
        self.addCleanup(client.close)
        return client

    def test_two_that_start_each_other(self):
        one = self.home("one")
        two = self.home("two", one=one)
        self.plug_in(one, two=two)
        client = self.client_of(one)
        wait_until(lambda: "two_hello_two" in self.names(client), 20, "the tools of the other")
        self.assertEqual(self.names(client).count("hello_one"), 1)
        self.assertNotIn("two_one_hello_one", self.names(client))  # it has that one itself
        self.assertEqual(self.text(client, "two_hello_two"), "hello from two")

    def test_a_server_that_plugs_in_itself(self):
        app = self.app(start=False)
        path = os.path.join(self.tempdir(), "socket")
        app.server.add_transport(UnixTransport(path))
        app.connectors.plug("me", {"socket": path})
        app.start()
        # The first attempt may have been made before there was a socket.
        wait_until(lambda: app.connectors.status()["me"]["state"] == "failed")
        with self.assertRaisesRegex(Exception, "that is this server itself"):
            app.connectors.refresh("me")
        self.assertEqual(self.names(self.ask(app)), [])


class Reaching(ServersCase):
    """Sockets and addresses."""

    def other(self):
        other = Hallway("behind", governor=False, resource_tools=False)

        @other.tool(read_only=True)
        def add(a: int, b: int) -> int:
            """Adds two numbers."""
            return a + b

        self.addCleanup(other.stop)
        return other

    def test_a_socket(self):
        path = os.path.join(self.tempdir(), "socket")
        other = self.other()
        other.server.add_transport(UnixTransport(path))
        other.start()
        app = self.app()
        app.connectors.plug("other", {"socket": path})
        app.connectors.refresh("other")
        client = self.ask(app)
        self.assertEqual(self.text(client, "other_add", a=1, b=2), "3")
        other.stop()
        self.assertIn("other", self.complaint(client, "other_add", a=1, b=2))
        other.start()
        self.assertEqual(self.text(client, "other_add", a=1, b=3), "4")

    def test_an_address(self):
        other = self.other()
        transport = other.http(0, token=TOKEN)
        other.start()
        url = f"http://127.0.0.1:{transport.port}/mcp"
        for protocol in ("auto", "legacy"):
            with self.subTest(protocol):
                app = self.app()
                app.connectors.plug(
                    "other",
                    {
                        "serverUrl": url,
                        "headers": {"Authorization": f"Bearer {TOKEN}"},
                        "protocol": protocol,
                    },
                )
                app.connectors.refresh("other")
                self.assertEqual(self.text(self.ask(app), "other_add", a=1, b=2), "3")
        app = self.app()
        app.connectors.plug("other", {"url": url})
        with self.assertRaisesRegex(Exception, "it refuses access. Maybe it wants a password"):
            app.connectors.refresh("other")

    def test_a_session_that_was_forgotten(self):
        """An old server that was started again answers 404."""
        other = self.other()
        transport = other.http(0, token=TOKEN)
        other.start()
        app = self.app()
        settings = {
            "url": f"http://127.0.0.1:{transport.port}/mcp",
            "headers": {"Authorization": f"Bearer {TOKEN}"},
            "protocol": "legacy",
        }
        plugged = app.connectors.plug("other", settings)
        app.connectors.refresh("other")
        client = self.ask(app)
        self.assertEqual(self.text(client, "other_add", a=1, b=2), "3")
        plugged._link._session = "forgotten"
        self.assertEqual(self.text(client, "other_add", a=1, b=2), "3")


class Broken(ServersCase):
    """What to say if it does not work."""

    def problem(self, **settings):
        app = self.app()
        try:
            app.connectors.plug("bad", settings)
            app.connectors.refresh("bad")
        except HallwayError as exc:
            return str(exc)
        raise AssertionError("it works")

    def test_programs(self):
        greeting = "print('hello, I am a server'); print('{]')"
        for command, more, problem in (
            ("no-such-program", {"args": ["x"]}, "there is no program no-such-program"),
            (python_command("raise SystemExit('no module foo')"), {}, "ended (1): no module foo"),
            (python_command(greeting), {}, "ended (0): hello, I am a server"),
            (python_command(""), {"cwd": "~/no/folder"}, "there is no folder ~/no/folder"),
            (python_command(""), {"env": {"KEY": "$NO_SUCH_VARIABLE"}}, "NO_SUCH_VARIABLE"),
        ):
            with self.subTest(command):
                self.assertIn(problem, self.problem(command=command, **more))

    def test_a_program_that_is_missing_in_termux(self):
        with (
            mock.patch("hallway.device.paths.is_termux", return_value=True),
            mock.patch.dict(os.environ, {"PATH": self.tempdir()}),
        ):
            self.assertIn("pkg install nodejs-lts", self.problem(command="npx", args=["x"]))
            self.assertIn("pkg install uv", self.problem(command="uvx some-server"))

    def test_a_program_that_says_nothing(self):
        with mock.patch("hallway.connectors.mcp._HELLO_SECONDS", 0.2):
            started = time.monotonic()
            self.problem(command=["sleep", "20"], timeout=0.2)
            self.assertLess(time.monotonic() - started, 8)

    def test_addresses(self):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                status = {"/sse": 405, "/page": 200}.get(self.path) or int(self.path[1:])
                self.send_response(status)
                if status == 307:
                    self.send_header("Location", "http://127.0.0.1:1/elsewhere")
                body = b"<html>hello</html>"
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_DELETE = do_POST

        web = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=web.serve_forever, args=(0.05,), daemon=True).start()
        self.addCleanup(web.server_close)
        self.addCleanup(web.shutdown)
        base = f"http://127.0.0.1:{web.server_port}"
        for url, problem in (
            (f"{base}/401", "it refuses access"),
            (f"{base}/404", "there is no MCP server at this address, which usually ends with"),
            (f"{base}/page", "there is no MCP server at this address"),
            (f"{base}/500", "500"),
            (f"{base}/307", "it has moved to http://127.0.0.1:1/elsewhere"),
            (f"{base}/sse", "the old transport of 2024"),
            ("http://127.0.0.1:9/mcp", "cannot connect"),
            ("https://8.8.8.8/mcp", "is in the internet"),
        ):
            with self.subTest(url):
                self.assertIn(problem, self.problem(url=url))
        self.assertIn("no-such-socket", self.problem(socket="/tmp/no-such-socket"))

    def test_settings(self):
        for settings, problem in (
            ({}, "needs one of command, url and socket"),
            ({"command": "a", "url": "http://b"}, "needs one of command, url and socket"),
            ({"url": "http://a/sse", "type": "sse"}, "the old transport of 2024"),
            ({"command": "a", "type": "carrier-pigeon"}, "type"),
        ):
            with self.subTest(settings), self.assertRaisesRegex(ConfigError, problem):
                McpServer(**settings)
        self.assertEqual(McpServer(httpUrl="http://a/mcp").url, "http://a/mcp")


class Foreign(unittest.TestCase):
    """Not every server follows the protocol to the letter."""

    def test_definitions(self):
        for kind, given, expected in (
            (TOOL, {"name": "a b"}, {"name": "a_b", "inputSchema": {"type": "object"}}),
            (
                TOOL,
                {
                    "name": "a",
                    "inputSchema": {"properties": {}},
                    "annotations": {"readOnlyHint": 1},
                },
                {
                    "name": "a",
                    "inputSchema": {"type": "object", "properties": {}},
                    "annotations": {},
                },
            ),
            (
                TOOL,
                {"name": "a", "outputSchema": {"type": 5}, "title": "A", "strange": 1},
                {"name": "a", "title": "A", "inputSchema": {"type": "object"}},
            ),
            (
                TOOL,
                {"name": "a", "title": ["A"], "description": "x", "_meta": {"k": 1}},
                {"name": "a", "description": "x", "inputSchema": {"type": "object"}},
            ),
            (RESOURCE, {"uri": "a://b"}, {"uri": "a://b", "name": "a://b"}),
            (PROMPT, {"name": "p", "arguments": None}, {"name": "p"}),
        ):
            with self.subTest(given):
                found = foreign.definition(kind, given, ["them"])
                self.assertEqual(found.pop("_meta")[versions.META_VIA], ["them"])
                self.assertEqual(found, expected)
        for kind, given, problem in (
            (TOOL, "x", "is not an object"),
            (TOOL, {"name": "a", "execution": {"taskSupport": "required"}}, "as a task"),
            (TOOL, {"name": "a", "inputSchema": {"type": "string"}}, ""),
            (TOOL, {}, ""),
            (RESOURCE, {}, ""),
        ):
            with self.subTest(given), self.assertRaisesRegex(DefinitionError, problem):
                foreign.definition(kind, given, [])
        self.assertEqual(foreign.passed({"_meta": {versions.META_VIA: ["a", 5]}}), ["a"])
        self.assertEqual(foreign.passed({"_meta": 5}), [])

    def test_results(self):
        for given, expected in (
            ({}, {"content": [], "isError": False}),
            (
                {"structuredContent": {"a": 1}, "isError": "yes"},
                {
                    "structuredContent": {"a": 1},
                    "isError": False,
                    "content": [{"type": "text", "text": '{"a": 1}'}],
                },
            ),
            (
                {"toolResult": [1], "_meta": {"own": 1, "io.modelcontextprotocol/x": 2}},
                {
                    "isError": False,
                    "content": [{"type": "text", "text": "[1]"}],
                    "_meta": {"own": 1},
                },
            ),
        ):
            with self.subTest(given):
                self.assertEqual(foreign.tool_result(given), expected)
        for given, expected in (
            ({"type": "text", "text": "a", "x": 1}, {"type": "text", "text": "a"}),
            (
                {"type": "image", "data": "AA=="},
                {"type": "image", "data": "AA==", "mimeType": ""},
            ),
            (
                {"type": "resource_link", "uri": "a://b"},
                {"type": "resource_link", "uri": "a://b", "name": "a://b"},
            ),
            (
                {"type": "resource", "resource": {"uri": "a://b", "text": "x"}},
                {"type": "resource", "resource": {"uri": "a://b", "text": "x"}},
            ),
            ({"type": "resource", "resource": 5}, None),
            ({"type": "hologram"}, None),
            ("text", None),
        ):
            with self.subTest(given):
                as_text = {"type": "text", "text": json.dumps(given)}
                self.assertEqual(foreign.block(given), expected or as_text)

    def test_messages(self):
        text = {"type": "text", "text": "a"}
        self.assertEqual(foreign.message(5), [])
        self.assertEqual(
            foreign.message({"role": "system", "content": "a"}), [{"role": "user", "content": text}]
        )
        self.assertEqual(
            foreign.message({"role": "assistant", "content": [text, None, text]}),
            [{"role": "assistant", "content": text}] * 2,
        )
        self.assertIsNone(foreign.piece({"uri": "a"}))
        self.assertEqual(
            foreign.piece({"blob": "AA==", "mimeType": "x/y"}, "a://b"),
            {"uri": "a://b", "mimeType": "x/y", "blob": "AA=="},
        )


if __name__ == "__main__":
    unittest.main()
