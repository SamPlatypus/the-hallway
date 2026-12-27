"""``tools/list`` and ``tools/call``, for tools inside the server's process."""

from __future__ import annotations

import datetime
import threading
import time
import unittest
from typing import Annotated

from hallway import Context, Field, Hallway, Result, Tool, ToolError, tool
from hallway.client import ClientError
from hallway.errors import RequestCancelled, RpcError, TransportError
from hallway.protocol import jsonrpc
from hallway.protocol.versions import LEGACY_VERSIONS, MODERN_VERSIONS
from hallway.registry.registry import Entry, Registry
from hallway.server.cancel import CancelToken
from hallway.testing import FakeContext, run
from hallway.throttle import ClientThrottle
from hallway.tools.advice import advice, tokens
from hallway.tools.builtin import calculate, now
from hallway.tools.feature import Tools
from hallway.tools.repair import repair
from hallway.transport.http import HttpTransport

from .support import TOKEN, ServerCase, in_thread, modern, post, wait_until


class ToolsCase(ServerCase):
    def tools(self, *things, start=True, transports=(), **options):
        """A server with some tools."""
        server = self.server(*transports, start=False)
        self.registry = server.mount(Registry())
        self.feature = server.mount(Tools(self.registry, **options))
        self.feature.add(*things)
        if start:
            server.start()
        return server

    def text(self, result):
        return "\n".join(block["text"] for block in result["content"])

    def assertFails(self, result, *fragments):
        self.assertTrue(result.get("isError"), result)
        for fragment in fragments:
            self.assertIn(fragment, self.text(result))


@tool(read_only=True)
def add(a: float, b: float = 1) -> float:
    """Adds two numbers."""
    return a + b


@tool
def echo(value: str) -> str:
    return value


class Calls(ToolsCase):
    def test_every_protocol_version(self):
        server = self.tools(add, echo)
        for version in (*MODERN_VERSIONS, *LEGACY_VERSIONS):
            with self.subTest(version):
                client = self.client(server, protocol=version)
                listed = client.list_tools()
                self.assertEqual([found["name"] for found in listed], ["add", "echo"])
                self.assertEqual("annotations" in listed[0], version >= "2025-03-26")
                result = client.call_tool("add", {"a": 1, "b": 2})
                self.assertEqual(self.text(result), "3.0")
                self.assertFalse(result["isError"])
                modern_client = version in MODERN_VERSIONS
                self.assertEqual("outputSchema" in listed[0], modern_client)
                self.assertEqual("structuredContent" in result, modern_client)
                self.assertEqual("resultType" in result, modern_client)
                self.assertEqual(client.capabilities["tools"], {"listChanged": True})
        self.assertNothingLoggedAbove("info")

    def test_structured_data(self):
        class Weather(Tool):
            output_schema = {
                "type": "object",
                "properties": {"degrees": {"type": "number"}},
                "required": ["degrees"],
            }

            def run(self, city: str):
                if city == "Atlantis":
                    raise ToolError("Atlantis has no weather.")
                if city == "Nowhere":
                    return Result("I do not know.", error=True)
                return {"degrees": 21 if city == "Rome" else "warm"}

        client = self.client(self.tools(Weather))
        good = client.call_tool("weather", {"city": "Rome"})
        self.assertEqual(good["structuredContent"], {"degrees": 21})
        self.assertEqual(self.text(good), '{"degrees": 21}')
        self.assertFails(client.call_tool("weather", {"city": "Atlantis"}), "no weather")
        self.assertFails(client.call_tool("weather", {"city": "Nowhere"}), "do not know")
        broken = client.call_tool("weather", {"city": "Oslo"})
        self.assertFails(broken, "something else than it promises", "degrees")
        self.assertNotIn("structuredContent", broken)
        self.assertLogged("something else than promised", "warning")

    def test_wrong_arguments_come_back_to_the_model(self):
        client = self.client(self.tools(add))
        result = client.call_tool("add", {"b": "many", "c": 1})
        self.assertFails(result, "arguments for add are not right", '"a"', "b", "c")
        self.assertEqual(self.text(result).count("\n"), 3)
        self.assertEqual(self.text(client.call_tool("add", {"A": "1", "b": 2})), "3.0")
        strict = self.client(self.tools(add, repair=False))
        self.assertFails(strict.call_tool("add", {"a": "1"}), "a: ")

    def test_protocol_errors(self):
        client = self.client(self.tools(add, echo))
        for params, text in (
            ({"name": "ad", "arguments": {}}, "Unknown tool: ad. Did you mean add?"),
            ({"name": "translate"}, "Unknown tool: translate"),
            ({}, '"name" must be a string'),
            ({"name": 5}, '"name" must be a string'),
            ({"name": "add", "arguments": [1]}, '"arguments" must be an object'),
        ):
            with (
                self.subTest(text),
                self.assertRaisesRegex(RpcError, text.replace("?", r"\?")) as c,
            ):
                client.request("tools/call", params)
            self.assertEqual(c.exception.code, jsonrpc.INVALID_PARAMS)

    def test_arguments_may_be_missing(self):
        client = self.client(self.tools(now))
        self.assertFalse(client.request("tools/call", {"name": "now"})["isError"])
        self.assertFalse(
            client.request("tools/call", {"name": "now", "arguments": None})["isError"]
        )

    def test_errors_in_a_tool(self):
        def broken(kind: str):
            if kind == "raw":
                raise RpcError(-1, "raw", {"a": 1})
            if kind == "exit":
                raise SystemExit
            if kind == "said":
                raise ToolError("Try something else.")
            return {}[kind]

        client = self.client(self.tools(broken))
        self.assertFails(client.call_tool("broken", {"kind": "x"}), "KeyError: 'x'")
        self.assertLogged("return {}[kind]", "warning")
        self.assertFails(client.call_tool("broken", {"kind": "exit"}), "ended itself")
        result = client.call_tool("broken", {"kind": "said"})
        self.assertEqual(self.text(result), "Try something else.")
        with self.assertRaises(RpcError) as caught:
            client.call_tool("broken", {"kind": "raw"})
        self.assertEqual((caught.exception.code, caught.exception.data), (-1, {"a": 1}))

    def test_long_and_noisy_texts(self):
        client = self.client(self.tools(echo, max_text=100))
        result = client.call_tool("echo", {"value": "\x1b[31mred\x1b[0m " + "x" * 200})
        text = self.text(result)
        self.assertTrue(text.startswith("red xxx"))
        self.assertIn("more characters were left out", text)
        self.assertLess(len(text), 200)

    def test_room_for_the_result(self):
        """A client can say how much its model can still read, but not ask for more."""

        @tool
        def room(ctx: Context) -> str:
            return f"{ctx.max_text} " + "x" * 5000

        client = self.client(self.tools(room, max_text=3000))
        for wanted, expected in ((None, 3000), (1000, 1000), (9000, 3000), (7, 500)):
            with self.subTest(wanted):
                text = self.text(client.call_tool("room", max_text=wanted))
                self.assertEqual(int(text.split()[0]), expected)
                self.assertLess(len(text), expected + 200)
        server_text = client.request(
            "tools/call", {"name": "room", "_meta": {"hallway/max_text": "many"}}
        )
        self.assertTrue(self.text(server_text).startswith("3000 "))
        self.assertEqual(run(room).text.split()[0], "20000")

    def test_events(self):
        server = self.tools(add, start=False)
        seen = []
        server.observe(lambda event, data: seen.append((event, data)))
        server.start()
        client = self.client(server)
        client.call_tool("add", {"a": 1})
        client.call_tool("add", {})
        calls = [data for event, data in seen if event == "tool"]
        self.assertEqual([(c["name"], c["failed"]) for c in calls], [("add", False), ("add", True)])
        self.assertLess(calls[0]["ms"], 1000)

    def test_many_calls_at_once(self):
        barrier = threading.Barrier(2, timeout=5)

        def meet(number: int) -> int:
            barrier.wait()
            return number

        client = self.client(self.tools(meet))
        calls = [in_thread(client.call_tool, "meet", {"number": n}) for n in (1, 2)]
        self.assertEqual([call()["structuredContent"] for call in calls], [1, 2])


class ContextFunctions(ToolsCase):
    def test_facts(self):
        folder = self.tempdir()
        seen = []

        @tool(timeout=20)
        def facts(ctx: Context):
            seen.append((ctx.client, ctx.data_dir, ctx.can_ask, ctx.can_sample, ctx.roots()))
            seen.append(ctx.time_left)

        server = self.tools(facts, data_dir=folder)
        self.client(server, name="me").call_tool("facts")
        self.assertEqual(seen[0], ("me", folder, False, False, []))
        self.assertTrue(19 < seen[1] <= 20)

    def test_progress_and_log(self):
        def work(ctx):
            ctx.progress(1, 2, "half")
            ctx.log({"when": datetime.date(2026, 1, 2)}, "warning")
            ctx.progress(2, 2)

        server = self.tools(work)
        for protocol in ("modern", "legacy"):
            with self.subTest(protocol):
                steps, logs = [], []
                client = self.client(
                    server, protocol=protocol, on_log=logs.append, log_level="info"
                )
                client.call_tool("work", on_progress=lambda *step: steps.append(step))
                wait_until(lambda: steps and steps[-1][0] == 2, what="the progress")
                self.assertEqual(steps[0], (1, 2, "half"))
                self.assertEqual(logs[0]["level"], "warning")
                self.assertEqual(logs[0]["data"], {"when": "2026-01-02"})
                self.assertEqual(logs[0]["logger"], "work")

    def test_questions(self):
        def plan(ctx):
            who = ctx.ask(
                "Who comes?",
                name=str,
                count=Annotated[int, Field("How many", ge=1)],
                day=datetime.date,
            )
            if who is None:
                return "nobody"
            if not ctx.confirm(f"{who['count']} times {who['name']} on {who['day']:%A}?"):
                return "not sure"
            word = ctx.sample("Say a word", system="Be brief", temperature=0)
            return f"{word} {who['name']} in {ctx.roots()[0]['name']}"

        server = self.tools(plan)
        answers = {
            "Who comes?": {"name": "Ada", "count": 2.0, "day": "2026-12-24"},
            "2 times Ada on Thursday?": {},
        }
        prompts = []

        def answer(params):
            content = answers.get(params["message"])
            return (
                {"action": "accept", "content": content}
                if content is not None
                else {"action": "decline"}
            )

        def sample(params):
            prompts.append(params)
            content = [{"type": "text", "text": "Hel"}, {"type": "text", "text": "lo"}]
            return {"role": "assistant", "content": content, "model": "m"}

        for protocol in ("modern", "legacy"):
            with self.subTest(protocol):
                client = self.client(
                    server,
                    protocol=protocol,
                    on_elicit=answer,
                    on_sample=sample,
                    roots=[{"uri": "file:///home", "name": "home"}],
                )
                self.assertEqual(self.text(client.call_tool("plan")), "Hello Ada in home")
                self.assertEqual(prompts[-1]["systemPrompt"], "Be brief")
                self.assertEqual(prompts[-1]["temperature"], 0)
                confirm = answers.pop("2 times Ada on Thursday?")
                self.assertEqual(self.text(client.call_tool("plan")), "not sure")
                form = answers.pop("Who comes?")
                self.assertEqual(self.text(client.call_tool("plan")), "nobody")
                answers["Who comes?"] = {"name": "Ada", "count": 0, "day": "2026-12-24"}
                self.assertFails(client.call_tool("plan"), "answer of the user cannot be used")
                answers.update({"Who comes?": form, "2 times Ada on Thursday?": confirm})

    def test_clients_that_cannot_answer(self):
        def ask(ctx):
            return ctx.confirm("Sure?")

        def sample(ctx):
            return ctx.sample("Hello")

        def careful(ctx):
            try:
                return ctx.confirm("Sure?")
            except ToolError as exc:
                return f"Without asking, because: {exc}"

        def refuse(params):
            raise RuntimeError("closed")

        server = self.tools(ask, sample, careful)
        silent = self.client(server, protocol="legacy")
        self.assertFails(silent.call_tool("ask"), "the app in use cannot ask them")
        self.assertFails(silent.call_tool("sample"), "does not offer one")
        self.assertIn("Without asking", self.text(silent.call_tool("careful")))
        # The current protocol has an error of its own for this.
        silent = self.client(server)
        for name, capability in (("ask", "elicitation"), ("sample", "sampling")):
            with self.assertRaises(RpcError) as caught:
                silent.call_tool(name)
            self.assertEqual(caught.exception.code, jsonrpc.MISSING_CLIENT_CAPABILITY)
            self.assertEqual(caught.exception.data, {"requiredCapabilities": {capability: {}}})
        self.assertIn("Without asking", self.text(silent.call_tool("careful")))
        broken = self.client(server, protocol="legacy", on_elicit=refuse)
        self.assertFails(broken.call_tool("ask"), "The client refused elicitation/create")
        self.assertIn("Without asking", self.text(broken.call_tool("careful")))

    def test_an_answer_belongs_to_its_question(self):
        """What the tool wants to know may change while the user thinks."""
        names = ["a.txt", "b.txt", "b.txt"]
        deleted = []

        def delete(ctx):
            name = names.pop(0)
            if ctx.confirm(f"Delete {name}?"):
                deleted.append(name)

        def agree(params):
            asked.append(params["message"])
            return {"action": "accept", "content": {}}

        asked = []
        client = self.client(self.tools(delete), on_elicit=agree)
        client.call_tool("delete")
        self.assertEqual(asked, ["Delete a.txt?", "Delete b.txt?"])
        self.assertEqual(deleted, ["b.txt"])

    def test_requests_in_the_form_of_the_protocol(self):
        """Several at once, and pages that the user has to open."""
        page = {"mode": "url", "message": "Log in", "url": "http://localhost/login"}
        prompt = {"role": "user", "content": {"type": "text", "text": "Hello"}}

        def everything(ctx):
            answers = ctx.ask_client(
                {
                    "page": {"method": "elicitation/create", "params": page},
                    "model": {
                        "method": "sampling/createMessage",
                        "params": {"messages": [prompt], "maxTokens": 5},
                    },
                }
            )
            return f"{answers['page']['action']}, {answers['model']['content']['text']}"

        for protocol in ("modern", "legacy"):
            with self.subTest(protocol):
                shown = []

                def answer(params, shown=shown):
                    shown.append(params)
                    return {"action": "accept"}

                hi = {"role": "assistant", "content": {"type": "text", "text": "Hi"}, "model": "m"}
                server = self.tools(everything)
                client = self.client(
                    server, protocol=protocol, on_url=answer, on_sample=lambda params: hi
                )
                result = client.call_tool("everything")
                self.assertEqual(self.text(result), "accept, Hi")
                # Only the protocol of 2025-11-25 gives such questions a number.
                number = shown[0].pop("elicitationId", None)
                self.assertEqual(number is not None, protocol == "legacy")
                self.assertEqual(shown, [page])


class Endings(ToolsCase):
    """Timeouts and cancellations inside the server's process."""

    def test_time_is_up(self):
        release = threading.Event()
        self.addCleanup(release.set)

        def wait(ctx):
            release.wait(5)
            ctx.log("too late")

        client = self.client(self.tools(wait, timeout=0.05))
        started = time.monotonic()
        self.assertFails(client.call_tool("wait"), "wait took longer than 0.05 seconds")
        self.assertLess(time.monotonic() - started, 2)
        client.call_tool("wait")
        client.call_tool("wait")
        # Three threads hang now. Do not add any more.
        self.assertFails(client.call_tool("wait"), "earlier calls never ended")
        release.set()
        wait_until(
            lambda: not [t for t in threading.enumerate() if t.name == "hallway-call"],
            what="the threads",
        )
        self.assertFalse(client.call_tool("wait")["isError"])

    def test_context_functions_end_a_call_that_is_over(self):
        ended = threading.Event()

        def count(ctx):
            try:
                while True:
                    ctx.progress(1)
                    time.sleep(0.005)
            except Exception:
                self.fail("this is no error that a tool should handle")
            finally:
                ended.set()

        server = self.tools(count, timeout=0.05)
        client = self.client(server)
        client.call_tool("count")
        self.assertTrue(ended.wait(5))
        ended.clear()
        token = CancelToken()
        self.feature.add(tool(timeout=30)(count))
        call = in_thread(lambda: client.call_tool("count", cancel=token))
        time.sleep(0.05)
        token.cancel()
        with self.assertRaises(RequestCancelled):
            call()
        self.assertTrue(ended.wait(5))

    def test_no_limit(self):
        def name_of_thread():
            return threading.current_thread().name

        client = self.client(self.tools(name_of_thread, timeout=None))
        self.assertNotEqual(self.text(client.call_tool("name_of_thread")), "hallway-call")

    def test_thinking_does_not_count(self):
        def ask(ctx):
            ctx.confirm("Sure?")
            return "done"

        def think(params):
            time.sleep(0.4)
            return {"action": "accept"}

        server = self.tools(ask, timeout=0.2)
        client = self.client(server, protocol="legacy", on_elicit=think)
        self.assertEqual(self.text(client.call_tool("ask")), "done")

    def test_too_many_calls(self):
        client = self.client(self.tools(echo, calls_per_minute=60))
        results = [client.call_tool("echo", {"value": "x"}) for _ in range(17)]
        self.assertEqual([r["isError"] for r in results], [False] * 15 + [True] * 2)
        self.assertFails(results[-1], "Too many tool calls", "Wait 1 seconds")

    def test_rate(self):
        rate = ClientThrottle(60)
        self.assertEqual([rate.wait("a") for _ in range(15)], [0] * 15)
        self.assertGreater(rate.wait("a"), 0.5)
        self.assertEqual(rate.wait("b"), 0)  # another client has its own budget
        rate._clients["a"]._at -= 2
        self.assertEqual(rate.wait("a"), 0)  # two seconds later
        for number in range(200):
            rate.wait(f"client {number}")
        for throttle in rate._clients.values():
            throttle._at -= 100
        rate.wait("new")
        self.assertEqual(len(rate._clients), 1)
        free = ClientThrottle(0)
        self.assertEqual([free.wait("a") for _ in range(500)], [0] * 500)


class Changes(ToolsCase):
    def test_adding_and_removing_while_running(self):
        server = self.tools(add)
        client = self.client(server)
        with client.listen(tools=True) as changes:
            self.feature.add(echo)
            self.assertEqual(changes.get(5)[0], "notifications/tools/list_changed")
            self.assertEqual(self.text(client.call_tool("echo", {"value": "hi"})), "hi")

            def replacement(value: str):
                return value.upper()

            self.feature.add(tool(name="echo")(replacement))
            self.assertEqual(self.text(client.call_tool("echo", {"value": "hi"})), "HI")
            self.assertTrue(self.feature.remove("echo"))
        self.assertFalse(self.feature.remove("echo"))
        with self.assertRaisesRegex(RpcError, "Unknown tool"):
            client.call_tool("echo", {"value": "hi"})

    def test_mistakes_are_reported_at_once(self):
        def bad(a: threading.Thread):
            pass

        for start in (False, True):
            with self.subTest(start=start):
                server = self.tools(add, start=start)
                with self.assertRaisesRegex(TypeError, "parameter a"):
                    self.feature.add(bad)
                if not start:
                    server.start()
                self.assertEqual(len(self.client(server).list_tools()), 1)
        with self.assertRaisesRegex(TypeError, "neither a function"):
            self.feature.add("add")

    def test_switched_off(self):
        server = self.tools(add, echo)
        self.registry.set_enabled("tool", "add", False)
        client = self.client(server)
        self.assertEqual([found["name"] for found in client.list_tools()], ["echo"])
        with self.assertRaisesRegex(RpcError, "Unknown tool: add"):
            client.call_tool("add", {"a": 1})

    def test_no_tools(self):
        client = self.client(self.tools())
        self.assertEqual(client.list_tools(), [])


class HeaderParameters(ToolsCase):
    def test_over_http(self):
        """A proxy can see some parameters without reading the request."""

        class Move(Tool):
            input_schema = {
                "type": "object",
                "properties": {
                    "room": {"type": "string", "x-mcp-header": "Room"},
                    "speed": {"type": "integer"},
                },
            }

            def run(self, **arguments):
                return str(arguments)

        http = HttpTransport(port=0, token=TOKEN)
        self.tools(Move, transports=[http])
        params = {"name": "move", "arguments": {"room": "attic"}}
        good = post(http, modern(1, "tools/call", params), {"Mcp-Param-Room": "attic"})
        self.assertEqual(self.text(good.json["result"]), "{'room': 'attic'}")
        for headers in ({}, {"Mcp-Param-Room": "cellar"}):
            bad = post(http, modern(1, "tools/call", params), headers)
            self.assertEqual(bad.json["error"]["code"], jsonrpc.HEADER_MISMATCH)
        first = self.feature._headers["move"]
        self.assertIs(self.feature._header_parameters("move"), first[1])  # not analysed again
        self.assertEqual(self.feature._header_parameters("nothing"), {})


OBJECT = {"type": "object"}


class Repairs(unittest.TestCase):
    def fixed(self, value, schema, expected, required=()):
        whole = {"type": "object", "properties": {"x": schema}, "required": list(required)}
        found = repair({"x": value}, whole)
        self.assertEqual(found, {} if expected is None else {"x": expected})
        if expected is not None:
            self.assertIs(type(found["x"]), type(expected))

    def test_types(self):
        for value, kind, expected in (
            ("5", "integer", 5),
            (" 5.0 ", "integer", 5),
            ("-5", "integer", -5),
            ("5.5", "integer", "5.5"),
            ("five", "integer", "five"),
            ("1.5", "number", 1.5),
            (".5", "number", 0.5),
            ("1e3", "number", 1000.0),
            ("1,5", "number", "1,5"),  # 1.5 or 15? Ask again.
            ("true", "boolean", True),
            ("No", "boolean", False),
            (1, "boolean", True),
            (2, "boolean", 2),
            (5, "string", "5"),
            (1.5, "string", "1.5"),
            (True, "string", "true"),
            ("a", "array", ["a"]),
            ('["a", "b"]', "array", ["a", "b"]),
            ("[a, b]", "array", ["[a, b]"]),
            ('{"a": 1}', "object", {"a": 1}),
            ("{'a': 1}", "object", "{'a': 1}"),
            ("[" * 100_000, "object", "[" * 100_000),
        ):
            with self.subTest(value=str(value)[:20], kind=kind):
                self.fixed(value, {"type": kind}, expected)

    def test_what_is_missing(self):
        self.fixed(None, {"type": "string"}, None)
        self.fixed("null", {"type": "integer"}, None)
        self.fixed("", {"type": "integer"}, None)
        self.fixed("", {"type": "string"}, "")
        whole = {"type": "object", "properties": {"x": {"type": ["integer", "null"]}}}
        self.assertEqual(repair({"x": "none"}, whole), {"x": None})
        required = {**whole, "properties": {"x": {"type": "integer"}}, "required": ["x"]}
        self.assertEqual(repair({"x": None}, required), {"x": None})  # still wrong

    def test_choices(self):
        colors = {"type": "string", "enum": ["Dark Red", "blue"]}
        self.fixed("dark_red", colors, "Dark Red")
        self.fixed("BLUE", colors, "blue")
        self.fixed("green", colors, "green")
        self.fixed("", colors, None)
        self.fixed("2", {"enum": [1, 2]}, 2)
        self.fixed(2, {"enum": ["1", "2"]}, "2")
        self.fixed("a", {"enum": ["A", "a."]}, "a")  # two are equally similar

    def test_inside(self):
        numbers = {"type": "array", "items": {"type": "integer"}}
        self.fixed(["1", 2], numbers, [1, 2])
        self.fixed("1", numbers, [1])
        self.fixed('{"n": "1"}', {**OBJECT, "properties": {"n": {"type": "integer"}}}, {"n": 1})
        self.fixed("5", {"anyOf": [{"type": "integer"}, {"type": "null"}]}, 5)
        self.fixed("5", {"anyOf": [{"type": "integer"}, {"type": "string"}]}, "5")
        self.fixed("5", {"anyOf": [{"type": "integer"}, {"const": 1}]}, "5")

    def test_references(self):
        schema = {
            "type": "object",
            "properties": {"tree": {"$ref": "#/$defs/Tree"}, "lost": {"$ref": "#/$defs/No"}},
            "$defs": {
                "Tree": {
                    "type": "object",
                    "properties": {
                        "size": {"type": "integer"},
                        "next": {"$ref": "#/$defs/Tree"},
                    },
                }
            },
        }
        self.assertEqual(
            repair({"tree": {"size": "1", "next": {"size": "2"}}, "lost": "3"}, schema),
            {"tree": {"size": 1, "next": {"size": 2}}, "lost": "3"},
        )
        # "There is none" is something else than a wrong value.
        self.assertEqual(repair({"tree": None}, schema), {})
        self.assertEqual(
            repair({"tree": {"size": 1, "next": "null"}}, schema), {"tree": {"size": 1}}
        )
        self.assertEqual(repair({"tree": None}, {**schema, "required": ["tree"]}), {"tree": None})

    def test_names(self):
        schema = {**OBJECT, "properties": {"file_name": {}, "a": {}, "A": {}}}
        self.assertEqual(repair({"fileName": 1}, schema), {"file_name": 1})
        self.assertEqual(repair({"File-Name": 1, "x": 2}, schema), {"file_name": 1, "x": 2})
        self.assertEqual(
            repair({"file_name": 1, "fileName": 2}, schema),
            {
                "file_name": 1,
                "fileName": 2,
            },
        )
        self.assertEqual(repair({"á": 1}, schema), {"á": 1})

    def test_wrapped_arguments(self):
        schema = {**OBJECT, "properties": {"a": {"type": "integer"}}}
        self.assertEqual(repair({"arguments": {"a": "1"}}, schema), {"a": 1})
        self.assertEqual(repair({"params": '{"a": 1}'}, schema), {"a": 1})
        self.assertEqual(repair({"params": "x"}, schema), {"params": "x"})
        named = {**OBJECT, "properties": {"input": OBJECT}}
        self.assertEqual(repair({"input": {"a": 1}}, named), {"input": {"a": 1}})

    def test_odd_schemas(self):
        for schema in (
            {},
            {"properties": 5},
            {"properties": {"x": True}},
            {"properties": {"x": {"type": 5, "anyOf": 5, "enum": 5}}, "required": 5},
            {"properties": {"x": {"$ref": "#/$defs/x"}}, "$defs": 5},
            {"properties": {"x": {"$ref": "http://example.com"}}},
        ):
            with self.subTest(schema):
                self.assertEqual(repair({"x": "1"}, schema), {"x": "1"})


class Builtin(unittest.TestCase):
    def test_now(self):
        text = run(now).text
        self.assertRegex(text, r"^\w+day, \d{4}-\d\d-\d\d, \d\d:\d\d \(.+, UTC[+-]\d\d:\d\d\)$")
        self.assertIn(time.strftime("%Y-%m-%d"), text)

    def test_calculate(self):
        for expression, result in (
            ("1 + 2 * 3", "7"),
            ("(1 + 2) * 3 =", "9"),
            ("2^10", "1024"),
            ("7 / 2", "3.5"),
            ("0.1 + 0.2", "0.3"),
            ("7 // 2", "3"),
            ("7 % 4", "3"),
            ("15% of 80", "12"),
            ("8%", "0.08"),
            ("1,234,567 + 1", "1234568"),
            ("max(1,200)", "200"),
            ("6 × 7 ÷ 2 − 1", "20"),
            ("sqrt(16) + abs(-2)", "6"),
            ("sin(pi)", "0"),
            ("round(2.567, 1)", "2.6"),
            ("factorial(20)", "2432902008176640000"),
            ("-3 ** 2", "-9"),
            ("ln(e)", "1"),
            ("2**100", str(2**100)),
        ):
            with self.subTest(expression):
                self.assertEqual(run(calculate, expression=expression).text, result)

    def test_calculate_refuses(self):
        for expression, text in (
            ("1 / 0", "Division by zero"),
            ("9**9**9**9", "too large"),
            ("1e308 * 10", "too large"),
            ("factorial(5000)", "too large"),
            ("factorial(-1)", "cannot be calculated"),
            ("(-8) ** (1/3)", "not a real number"),
            ("sqrt(-1)", "cannot be calculated"),
            ("200 + 15%", "two things"),
            ("x + 1", '"x" is unknown'),
            ("open('a')", '"open" is unknown'),
            ("().__class__", "not an arithmetic"),
            ("'a' * 5", "not an arithmetic"),
            ("[1]", "not an arithmetic"),
            ("1 if 1 else 2", "not an arithmetic"),
            ("max(1, key=abs)", "not an arithmetic"),
            ("sin", '"sin" is unknown'),
            ("1 +", "not an arithmetic"),
            ("", "not an arithmetic"),
            ("(" * 240 + "1" + ")" * 240, "not an arithmetic"),
            ("1" * 600, "too long"),
            ("max()", "cannot be calculated"),
        ):
            with self.subTest(expression[:20]):
                result = run(calculate, expression=expression)
                self.assertTrue(result.is_error, result)
                self.assertIn(text, result.text)

    def test_advice(self):
        def of(function, **options):
            [found] = tool(**options)(function).__hallway__
            return advice(found.definition())

        def good(name: Annotated[str, "Which one"]):
            """Reads a note."""

        def bad(a, b, c, d, e, f, where: dict[str, int], many: list[dict]):
            pass

        self.assertEqual(of(good, read_only=True), [])
        self.assertEqual(len(of(bad, name="TooLongAndMixed")), 6)
        good.__doc__ = "x" * 500
        [text] = of(good, destructive=False)
        self.assertIn("500 characters", text)
        [found] = now.__hallway__
        self.assertTrue(20 < tokens(found.definition()) < 60)


def same(x):
    return x


class TestingHelpers(ServerCase):
    def test_run(self):
        self.assertEqual(run(add, a="1", b=2).data, 3.0)
        self.assertEqual(run(same, x=1).text, "1")  # without a decorator
        result = run(add)
        self.assertTrue(result.is_error)
        self.assertIn("error", repr(result))
        self.assertIn("required", result.text)

        def broken():
            raise KeyError("x")

        with self.assertRaises(KeyError):
            run(broken)

    def test_two_decorators(self):
        both = tool(name="b")(tool(name="a")(same))
        self.assertEqual([found.key for found in both.__hallway__], ["a", "b"])
        tool(name="a", read_only=True)(same)
        self.assertEqual([found.key for found in same.__hallway__], ["b", "a"])
        del same.__hallway__

    def test_fake_context(self):
        def everything(ctx):
            ctx.progress(1, 2, "x")
            ctx.log("note")
            with open(f"{ctx.data_dir}/a.txt", "w", encoding="utf-8") as file:
                file.write("x")
            answers = ctx.confirm("A?"), ctx.confirm("B?"), ctx.ask("C?", n=int)
            return [*answers, ctx.sample("D?"), len(ctx.roots())]

        ctx = FakeContext(answers=[True, None, {"n": 1}], samples=["d"], roots=[{}])
        self.assertEqual(run(everything, ctx=ctx).text, '[true, false, {"n": 1}, "d", 1]')
        self.assertEqual(ctx.questions, ["A?", "B?", "C?"])
        self.assertEqual((ctx.prompts, ctx.messages), (["D?"], ["note"]))
        self.assertEqual(ctx.steps, [(1, 2, "x")])
        with self.assertRaisesRegex(AssertionError, "no answer is left for: A?"):
            run(everything, ctx=ctx)
        self.assertIn("cannot ask", run(everything).text)
        with self.assertRaisesRegex(AssertionError, "no sample is left"):
            FakeContext(samples=[]).sample("x")
        self.assertEqual(FakeContext(data_dir="/x").data_dir, "/x")


class Application(ServerCase):
    def test_decorators_and_client(self):
        app = Hallway("my-app", "2.0", builtin=True, instructions="Be nice")

        @app.tool
        def one() -> int:
            return 1

        @app.tool(read_only=True, name="two")
        def another() -> int:
            return one() + 1

        self.assertEqual((one(), another()), (1, 2))
        with app, app.client() as client:
            self.assertEqual(client.server_info["name"], "my-app")
            self.assertEqual(client.instructions, "Be nice")
            names = [found["name"] for found in client.list_tools()]
            self.assertEqual(names, ["calculate", "now", "one", "two"])
            self.assertEqual(client.call_tool("two")["structuredContent"], 2)
        with self.assertRaises(ClientError):
            client.call_tool("two")

    def test_a_client_without_a_running_server(self):
        """It says so at once instead of waiting for an answer."""
        app = Hallway("my-app")
        for state in ("created", "stopped"):
            with self.subTest(state):
                started = time.monotonic()
                with self.assertRaisesRegex(TransportError, "not running. Start it first"):
                    app.client().connect()
                self.assertLess(time.monotonic() - started, 5)
                app.start()
                app.stop()

    def test_unknown_options(self):
        with self.assertRaises(TypeError):
            Hallway(max_texts=5)

    def test_entries_know_their_source(self):
        app = Hallway("my-app")
        app.tools.add(add)
        with app:
            entry = app.registry.get("tool", "add")
            self.assertIsInstance(entry, Entry)
            self.assertEqual([s.id for s in app.registry.sources()], ["my-app/tools"])


if __name__ == "__main__":
    unittest.main()
