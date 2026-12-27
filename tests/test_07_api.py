"""Stage 7: what other apps can do without MCP."""

from __future__ import annotations

import contextlib
import http.client
import json
import os
import threading
import time
import unittest
from dataclasses import dataclass, field
from unittest import mock
from urllib.parse import quote

from hallway import Hallway, Image, Reply, tool
from hallway.chat.approval import ALWAYS, NO, YES, Approval, is_harmless
from hallway.chat.form import Call, write_call
from hallway.device import question, termux
from hallway.errors import RequestCancelled, ToolError
from hallway.registry.schema import Schema
from hallway.server.cancel import CancelToken
from hallway.transport.rest import adapt, reply
from tests.support import pretend_programs, wait_until
from tests.test_07_chat import AgentCase

TOKEN = "correct-horse-battery"


@dataclass
class Branch:
    name: str
    parts: list[Branch] = field(default_factory=list)


class Response:
    def __init__(self, answer):
        self.status = answer.status
        self.headers = {name.lower(): value for name, value in answer.getheaders()}
        self.body = answer.read()

    @property
    def json(self):
        return json.loads(self.body)

    @property
    def problem(self):
        return self.status, self.json["error"]["message"]


class ApiCase(AgentCase):
    """A server that other apps can reach."""

    token = TOKEN

    def serve(self, app=None, **options):
        self.app = app or Hallway("test", calls_per_minute=0)
        options.setdefault("token", self.token)
        self.transport = self.app.http(0, allow_anonymous=options["token"] is None, **options)
        self.addCleanup(self.app.server.stop, grace=0.1)
        self.app.start()
        return self.app

    def connect(self):
        connection = http.client.HTTPConnection("127.0.0.1", self.transport.port, timeout=10)
        self.addCleanup(connection.close)
        return connection

    def send(self, method, path, body=None, headers=None):
        """Send a request. Returns the response while it is still arriving."""
        given = {} if self.transport.token is None else {"Authorization": f"Bearer {TOKEN}"}
        if body is not None and not isinstance(body, (bytes, str)):
            body = json.dumps(body)
            given["Content-Type"] = "application/json"
        connection = self.connect()
        connection.request(method, path, body, {**given, **(headers or {})})
        self.connection = connection
        return connection.getresponse()

    def request(self, method, path, body=None, headers=None):
        return Response(self.send(method, path, body, headers))


class Rest(ApiCase):
    def test_tools(self):
        @tool(read_only=True, title="Adding")
        def add(a: int, b: int = 1) -> int:
            """Adds two numbers."""
            return a + b

        self.serve().tools.add(add)
        found = self.request("GET", "/api/tools")
        self.assertEqual((found.status, found.headers["content-type"]), (200, "application/json"))
        (described,) = found.json
        self.assertEqual(described["name"], "add")
        self.assertEqual(described["title"], "Adding")
        self.assertEqual(described["description"], "Adds two numbers.")
        self.assertEqual(described["parameters"]["required"], ["a"])
        self.assertFalse(described["changes_something"])
        self.assertEqual(self.request("GET", "/api/tools/add").json, described)
        self.assertEqual(self.request("GET", "/api/tools/x").problem, (404, "there is no tool x"))

        answer = self.request("POST", "/api/tools/add", {"a": 2, "b": 3})
        self.assertEqual((answer.status, answer.json), (200, {"text": "5", "data": 5}))
        # What an app cannot express is repaired, as for a model.
        self.assertEqual(self.request("POST", "/api/tools/add", {"a": "2"}).json["text"], "3")
        answer = self.request("POST", "/api/tools/add", {"b": 3})
        self.assertEqual(answer.status, 422)
        self.assertIn("a", answer.problem[1])
        self.assertEqual(
            self.request("POST", "/api/tools/x", {}).problem, (404, "there is no tool x")
        )

    def test_results(self):
        def both() -> Reply:
            return Reply("Two lamps", data=[{"name": "a"}, {"name": "b"}])

        def photo():
            return ["A cat", Image(b"\x89PNG", "image/png")]

        def fail() -> str:
            raise ToolError("The lamp is broken")

        def crash() -> str:
            return 1 / 0

        self.serve().tools.add(both, photo, fail, crash)
        self.assertEqual(self.request("POST", "/api/tools/both").json["text"], "Two lamps")
        found = self.request("POST", "/api/tools/photo").json
        self.assertEqual(found["text"], "A cat")
        self.assertEqual([block["type"] for block in found["content"]], ["text", "image"])
        self.assertEqual(
            self.request("POST", "/api/tools/fail").problem, (422, "The lamp is broken")
        )
        self.assertEqual(self.request("POST", "/api/tools/crash").status, 422)

    def test_bodies(self):
        """Apps that can only send forms are welcome, too."""

        def add(a: int, b: int) -> int:
            return a + b

        self.serve().tools.add(add)
        form = {"Content-Type": "application/x-www-form-urlencoded; charset=utf-8"}
        path = "/api/tools/add"
        self.assertEqual(self.request("POST", path, "a=2&b=3", form).json["text"], "5")
        # curl -d calls JSON a form.
        self.assertEqual(self.request("POST", path, '{"a": 2, "b": 3}', form).json["text"], "5")
        self.assertEqual(self.request("POST", path, '{"a": 2, "b": 3}').json["text"], "5")
        for body in ("{", "[1]", '"a"', "5"):
            with self.subTest(body):
                self.assertEqual(self.request("POST", path, body).status, 400)

    def test_who_may_ask(self):
        self.serve()
        cases = [
            ({"Authorization": "Bearer wrong"}, 401),
            ({"Authorization": ""}, 401),
            ({"Host": "evil.example"}, 403),
            ({"Origin": "https://evil.example"}, 403),
            ({"Origin": "http://localhost:3000"}, 200),
        ]
        for headers, status in cases:
            for path in ("/api/tools", "/v1/nothing", "/openapi.json"):
                with self.subTest(f"{headers} {path}"):
                    expected = 404 if status == 200 and path == "/v1/nothing" else status
                    self.assertEqual(self.request("GET", path, headers=headers).status, expected)
        found = self.request(
            "OPTIONS",
            "/v1/chat/completions",
            headers={
                "Authorization": "",
                "Origin": "http://localhost:3000",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "authorization,x-stainless-os,x-evil",
            },
        )
        self.assertEqual(found.status, 204)
        self.assertEqual(
            found.headers["access-control-allow-headers"], "authorization, x-stainless-os"
        )
        self.assertEqual(found.headers["access-control-allow-origin"], "http://localhost:3000")

    def test_without_a_password(self):
        """Then a page of another site could send a form. So only JSON is accepted."""

        def add(a: int, b: int) -> int:
            return a + b

        self.serve(token=None).tools.add(add)
        self.assertEqual(self.request("POST", "/api/tools/add", {"a": 2, "b": 3}).status, 200)
        for kind in ("application/x-www-form-urlencoded", "text/plain", ""):
            with self.subTest(kind):
                headers = {"Content-Type": kind}
                found = self.request("POST", "/api/tools/add", '{"a": 2, "b": 3}', headers)
                self.assertEqual(found.status, 415)

    def test_other_addresses(self):
        self.serve()
        index = self.request("GET", "/api").json
        self.assertEqual(index["name"], "test")
        self.assertIn("POST /api/tools", index["addresses"])
        self.assertEqual(self.request("GET", "/api/").json, index)
        for method, path, status in (
            ("GET", "/api/nothing", 404),
            ("GET", "/apitools", 404),
            ("GET", "/nothing", 404),
            ("DELETE", "/api/tools/x", 405),
            ("POST", "/openapi.json", 405),
            ("POST", "/api/read", 405),
            ("GET", "/api/read", 400),
        ):
            with self.subTest(f"{method} {path}"):
                found = self.request(method, path)
                self.assertEqual(found.status, status)
                self.assertTrue(found.json["error"]["message"])
        head = self.request("HEAD", "/api/tools")
        self.assertEqual((head.status, head.body), (200, b""))

    def test_resources(self):
        folder = os.path.join(self.tempdir(), "my notes")
        os.mkdir(folder)
        with open(os.path.join(folder, "ä b.html"), "w", encoding="utf-8") as file:
            file.write("<b>ä</b>")
        with open(os.path.join(folder, "x.png"), "wb") as file:
            file.write(b"\x89PNG")
        app = self.serve()
        app.share.folder(folder)
        listed = {item["name"]: item["uri"] for item in self.request("GET", "/api/resources").json}
        page = self.request("GET", f"/api/read?uri={quote(listed['my notes/ä b.html'])}")
        self.assertEqual((page.status, page.body.decode()), (200, "<b>ä</b>"))
        self.assertEqual(page.headers["content-type"], "text/html; charset=utf-8")
        self.assertEqual(page.headers["content-security-policy"], "sandbox")
        image = self.request("GET", f"/api/read?uri={quote(listed['my notes/x.png'])}")
        self.assertEqual((image.headers["content-type"], image.body), ("image/png", b"\x89PNG"))
        self.assertEqual(self.request("GET", "/api/read?uri=file:///etc/passwd").status, 404)

        @app.resource("lamp://state")
        def state() -> str:
            raise ToolError("the lamp has no power")

        failed = self.request("GET", "/api/read?uri=lamp://state")
        self.assertEqual(failed.status, 500)
        self.assertEqual(failed.json["error"]["message"], "the lamp has no power")

    def test_prompts(self):
        app = self.serve()

        @app.prompt
        def greet(name: str, times: int = 1) -> str:
            """Greets."""
            return f"Hello {name}! " * times

        (listed,) = self.request("GET", "/api/prompts").json
        self.assertEqual(listed["name"], "greet")
        found = self.request("POST", "/api/prompts/greet", {"name": "Ada", "times": 2}).json
        self.assertEqual(found["text"].strip(), "Hello Ada! Hello Ada!")
        self.assertEqual(found["messages"][0]["role"], "user")
        self.assertEqual(self.request("POST", "/api/prompts/greet", {}).status, 400)
        self.assertEqual(self.request("POST", "/api/prompts/x", {}).status, 404)

    def test_an_address_of_the_application(self):
        self.serve()
        sizes = []

        def shop(exchange):
            sizes.append(len(exchange.request.body))
            reply(exchange, {"tea": 3.5})

        self.transport.routes["/shop"] = shop
        self.transport.rooms["/shop"] = 6_000_000
        for path in ("/shop", "/shop/tea"):
            with self.subTest(path):
                found = self.request("POST", path, "x" * 5_000_000)
                self.assertEqual((found.status, found.json), (200, {"tea": 3.5}))
        self.assertEqual(sizes, [5_000_000] * 2)
        self.assertEqual(self.request("GET", "/shopping").status, 404)
        refused = self.request("GET", "/shop", headers={"Authorization": "Bearer wrong-password"})
        self.assertEqual(refused.status, 401)

    def test_long_lists(self):
        """They come in one piece, although MCP sends them in several."""
        app = self.serve()

        def make(number):
            def function() -> str:
                return ""

            function.__name__ = f"tool_{number:03}"
            return function

        app.tools.add(*[make(number) for number in range(230)])
        found = self.request("GET", "/api/tools").json
        self.assertEqual([t["name"] for t in found], [f"tool_{n:03}" for n in range(230)])

    def test_openapi(self):
        def tree(node: Branch, depth: int = 1, other: Branch | None = None) -> list[Branch]:
            """Grows."""
            return [node]

        app = self.serve()
        app.tools.add(tree)
        document = self.request("GET", "/openapi.json").json
        self.assertEqual(document["openapi"], "3.1.0")
        self.assertEqual(document["servers"], [{"url": f"http://127.0.0.1:{self.transport.port}"}])
        operation = document["paths"]["/api/tools/tree"]["post"]
        self.assertEqual((operation["operationId"], operation["description"]), ("tree", "Grows."))
        self.assertEqual(document["security"], [{"token": []}])
        # What is sent and what comes back fits the schemas. Their references are looked up in
        # the whole document, the way other programs do it.
        [body, answer] = (
            Schema({**part["content"]["application/json"]["schema"], **document})
            for part in (operation["requestBody"], operation["responses"]["200"])
        )
        sent = {"node": {"name": "a", "parts": [{"name": "b"}]}, "depth": 2}
        self.assertEqual(body.problems(sent), [])
        for wrong in ({}, {"node": {"name": "a", "parts": [{"nam": "b"}]}}, {**sent, "x": 1}):
            self.assertFalse(body.is_valid(wrong), wrong)
        for more in ({}, {"other": None}):
            found = self.request("POST", "/api/tools/tree", {**sent, **more}).json
            self.assertEqual(found["data"][0]["parts"][0]["name"], "b")
            self.assertEqual(answer.problems(found), [])
        self.assertFalse(answer.is_valid({"data": [{"name": "a", "parts": [{}]}]}))

    def test_schemas_of_others(self):
        """Other servers have other ways to write them."""
        shared = {"x.b": {}}
        schema = {
            "$schema": "http://json-schema.org/draft-07/schema#",
            "$id": "https://example.org/x",
            "type": "object",
            "properties": {
                "definitions": {"anyOf": [{"type": "string"}, {"type": "null"}]},
                "a": {"$ref": "#/definitions/a%20b~1c", "description": "One"},
                "b": {"$ref": "#/properties/definitions/anyOf/0"},
                "me": {"type": "array", "items": {"$ref": "#"}},
                "lost": {"$ref": "#/definitions/no", "description": "Two"},
                "away": {"$ref": "https://example.org/other"},
                "$ref": {"type": "string", "default": {"$ref": "#/no"}},
            },
            "definitions": {"a b/c": {"const": 1}, "unused": {"const": 2}},
        }
        found = adapt(schema, "x", shared)
        self.assertEqual(
            found["properties"],
            {
                "definitions": {"anyOf": [{"type": "string"}, {"type": "null"}]},
                "a": {"$ref": "#/components/schemas/x.a_20b_1c", "description": "One"},
                "b": {"$ref": "#/components/schemas/x.0"},
                "me": {"type": "array", "items": {"$ref": "#/components/schemas/x"}},
                "lost": {"description": "Two"},
                "away": {},
                "$ref": {"type": "string", "default": {"$ref": "#/no"}},
            },
        )
        self.assertEqual(list(found), ["type", "properties"])
        self.assertEqual(shared["x"], found)
        self.assertEqual(shared["x.a_20b_1c"], {"const": 1})
        self.assertEqual(shared["x.0"], {"type": "string"})
        self.assertEqual(set(shared), {"x", "x.b", "x.0", "x.a_20b_1c"})
        # Two tools may have the same names for different things.
        schema = {"$ref": "#/$defs/b", "$defs": {"b": {"type": "null"}}}
        self.assertEqual(adapt(schema, "x", shared), {"$ref": "#/components/schemas/x.b_2"})
        self.assertEqual((shared["x.b"], shared["x.b_2"]), ({}, {"type": "null"}))

    def test_hanging_up_ends_the_tool(self):
        started, ended = threading.Event(), threading.Event()

        def wait(ctx) -> str:
            started.set()
            try:
                while True:
                    ctx.progress(1)
                    time.sleep(0.02)
            finally:
                ended.set()

        wait.__annotations__["ctx"] = "Context"
        self.serve().tools.add(wait)
        connection = self.connect()
        connection.request("POST", "/api/tools/wait", "{}", {"Authorization": f"Bearer {TOKEN}"})
        self.assertTrue(started.wait(5))
        connection.close()
        self.assertTrue(ended.wait(5))
        wait_until(lambda: not self.app.server.connections)

    def test_nothing_is_left(self):
        self.serve()
        for _ in range(3):
            self.request("GET", "/api/tools")
        wait_until(lambda: not self.app.server.connections)


def call(name, /, **arguments):
    return write_call(Call(name, arguments))


class Completions(ApiCase):
    """The address for chat apps."""

    def chat(self, *messages, **more):
        messages = [{"role": "user", "content": m} if isinstance(m, str) else m for m in messages]
        body = {"model": "any", "messages": messages, **more}
        return self.request("POST", "/v1/chat/completions", body)

    def events(self, response):
        """The events of a stream, and its end."""
        lines = [line for line in response.body.decode().split("\n") if line.startswith("data:")]
        self.assertEqual(lines.pop(), "data: [DONE]")
        return [json.loads(line[5:]) for line in lines]

    def app_with(self, fake, *tools):
        app = Hallway("test", calls_per_minute=0, model=fake.url)
        app.tools.add(*tools)
        return self.serve(app)

    def test_answers(self):
        fake = self.model("Hello there")
        self.app_with(fake)
        found = self.chat("Hi")
        self.assertEqual(found.status, 200)
        answer = found.json
        self.assertEqual(answer["object"], "chat.completion")
        self.assertEqual(answer["model"], "tiny.gguf")
        (choice,) = answer["choices"]
        self.assertEqual(choice["message"], {"role": "assistant", "content": "Hello there"})
        self.assertEqual(choice["finish_reason"], "stop")
        self.assertIn("total_tokens", answer["usage"])

    def test_streams(self):
        fake = self.model("Hello there you")
        self.app_with(fake)
        options = {"include_usage": True}
        found = self.chat("Hi", stream=True, stream_options=options, return_progress=True)
        self.assertEqual((found.status, found.headers["content-type"]), (200, "text/event-stream"))
        events = self.events(found)
        self.assertEqual({event["object"] for event in events}, {"chat.completion.chunk"})
        self.assertEqual(len({event["id"] for event in events}), 1)
        deltas = [event["choices"][0]["delta"] for event in events if event["choices"]]
        self.assertEqual(deltas[0], {"role": "assistant", "content": ""})
        self.assertEqual("".join(d.get("content", "") for d in deltas), "Hello there you")
        progress = [event["prompt_progress"] for event in events if "prompt_progress" in event]
        self.assertEqual(progress, [{"total": 9, "processed": 3}])
        self.assertEqual(events[-2]["choices"][0]["finish_reason"], "stop")
        self.assertEqual((events[-1]["choices"], "usage" in events[-1]), ([], True))

    def test_photos(self):
        """They are larger than any message of MCP may be."""
        fake = self.model("A cat", images=True)
        self.app_with(fake)
        url = "data:image/jpeg;base64," + "A" * 6_000_000
        content = [
            {"type": "text", "text": "Who?"},
            {"type": "image_url", "image_url": {"url": url}},
        ]
        body = {"messages": [{"role": "user", "content": content}]}
        found = self.request("POST", "/v1/chat/completions", body)
        self.assertEqual(found.json["choices"][0]["message"]["content"], "A cat")
        self.assertIn(url, json.dumps(fake.requests[-1][2]["messages"][-1]))
        for path, headers in (
            ("/v1/chat/completions", {"Authorization": "Bearer wrong-password"}),
            ("/api/tools/x", {}),
            ("/v1x/chat", {}),
        ):
            # The server hangs up before everything has arrived.
            with self.subTest(path), contextlib.suppress(ConnectionError):
                self.assertEqual(self.request("POST", path, body, headers).status, 413)

    def test_uses_tools(self):
        """The app sees the answer, and what was done as a thought."""

        @tool(read_only=True)
        def battery() -> str:
            return "63 %"

        @tool(read_only=True)
        def broken() -> str:
            raise ToolError("no")

        answers = ["Let me see." + call("battery"), call("broken"), "It is 63 %."]
        self.app_with(self.model(*answers), battery, broken)
        message = self.chat("Battery?").json["choices"][0]["message"]
        self.assertEqual(message["content"], "Let me see.\n\nIt is 63 %.")
        thoughts = "battery()\nbroken()\nThat did not work: no\n"
        self.assertEqual(message["reasoning_content"], thoughts)
        self.app_with(self.model(*answers), battery, broken)
        events = self.events(self.chat("Battery?", stream=True))
        deltas = [event["choices"][0]["delta"] for event in events]
        self.assertEqual("".join(d.get("reasoning_content", "") for d in deltas), thoughts)
        self.assertEqual(
            "".join(d.get("content", "") for d in deltas), "Let me see.\n\nIt is 63 %."
        )

    def test_asks_before_changes(self):
        done = []

        def lamp(on: bool) -> str:
            done.append(on)
            return "ok"

        with mock.patch.object(termux, "program", return_value=None):
            fake = self.model(call("lamp", on=True), "I have done it.")
            self.app_with(fake, lamp)
            message = self.chat("Light!").json["choices"][0]["message"]
            self.assertEqual(
                message["content"],
                "This has to be allowed first, with: hallway config chat.allow lamp",
            )
            self.assertEqual((len(fake.requests), done), (1, []))
            fake.answers = [call("lamp", on=True), "Done."]
            self.app.chat.allow = ["lamp"]
            self.chat("Light!")
            self.assertEqual(done, [True])

    def test_tools_of_the_app(self):
        """The app carries them out itself, and comes back with the result."""

        @tool(read_only=True)
        def battery() -> str:
            return "63 %"

        fake = self.model(call("battery"), call("open_map", place="Rome"))
        self.app_with(fake, battery)
        function = {
            "name": "open_map",
            "description": "Shows a map.",
            "parameters": {
                "type": "object",
                "properties": {"place": {"type": "string"}},
                "required": ["place"],
            },
        }
        tools = [{"type": "function", "function": function}]
        (choice,) = self.chat("Rome?", tools=tools).json["choices"]
        self.assertEqual(choice["finish_reason"], "tool_calls")
        (wanted,) = choice["message"]["tool_calls"]
        self.assertEqual(wanted["function"]["name"], "open_map")
        self.assertEqual(json.loads(wanted["function"]["arguments"]), {"place": "Rome"})
        self.assertIn("def open_map(place: str)", str(fake.requests[0][2]["messages"][0]))

        fake.answers = ["Here it is."]
        result = {"role": "tool", "tool_call_id": wanted["id"], "content": "shown"}
        answer = self.chat("Rome?", choice["message"], result, tools=tools).json
        self.assertEqual(answer["choices"][0]["message"]["content"], "Here it is.")
        self.assertIn("```tool_output\nshown\n```", fake.requests[-1][2]["messages"][-1]["content"])

        fake.answers = [call("open_map", place="Oslo")]
        events = self.events(self.chat("Oslo?", tools=tools, stream=True))
        (wanted,) = events[-2]["choices"][0]["delta"]["tool_calls"]
        self.assertEqual((wanted["index"], wanted["function"]["name"]), (0, "open_map"))
        self.assertEqual(events[-1]["choices"][0]["finish_reason"], "tool_calls")

    def test_the_bare_model(self):
        """An app that wants no tools, or an exact form, gets what it wants."""

        def lamp() -> str:
            return "ok"

        fake = self.model("{}")
        self.app_with(fake, lamp)
        form = {"type": "json_object"}
        self.chat("Hi", response_format=form)
        self.assertEqual(fake.requests[-1][2]["response_format"], form)
        self.assertNotIn("grammar", fake.requests[-1][2])
        self.chat("Hi", tool_choice="none")
        self.assertNotIn("grammar", fake.requests[-1][2])
        self.chat("Hi")
        self.assertIn("grammar", fake.requests[-1][2])

    def test_what_is_passed_on(self):
        fake = self.model("Arr")
        self.app_with(fake)
        self.app.chat.system = "You are a pirate."
        self.chat("Hi", temperature=0.9, max_completion_tokens=7, stop=["x"], n=3)
        body = fake.requests[-1][2]
        self.assertEqual((body["temperature"], body["max_tokens"], body["stop"]), (0.9, 7, ["x"]))
        self.assertNotIn("n", body)
        self.assertIn("You are a pirate.", body["messages"][0]["content"])
        system = {"role": "developer", "content": [{"type": "text", "text": "You are a poet."}]}
        self.chat(system, "Hi")
        self.assertIn("You are a poet.", fake.requests[-1][2]["messages"][0]["content"])
        self.assertNotIn("pirate", fake.requests[-1][2]["messages"][0]["content"])

    def test_refuses(self):
        self.app_with(self.model("Hello"))
        path = "/v1/chat/completions"
        for body in (
            [],
            {},
            {"messages": []},
            {"messages": ["Hi"]},
            {"messages": [{"role": "robot", "content": "Hi"}]},
            {"messages": [{"role": "user", "content": 5}]},
            {"messages": [{"role": "user", "content": [5]}]},
            {"messages": [{"role": "system", "content": "Hi"}]},
            {"messages": [{"role": "user", "content": "Hi"}], "tools": [{}]},
        ):
            with self.subTest(str(body)):
                self.assertEqual(self.request("POST", path, body).status, 400)
        self.assertEqual(self.request("GET", path).status, 405)
        self.assertEqual(self.request("POST", "/v1/embeddings", {}).status, 404)
        models = self.request("GET", "/v1/models").json
        self.assertEqual([model["id"] for model in models["data"]], ["tiny.gguf"])
        self.assertEqual(self.request("GET", "/v1/models/tiny.gguf").json["id"], "tiny.gguf")

    def test_no_model(self):
        """Without one, the error says so. With a stream, it still has a status."""
        fake = self.model("Hello")
        app = Hallway("test", model=fake.url)
        fake.stop()
        self.serve(app)
        for more in ({}, {"stream": True}):
            with self.subTest(str(more)):
                status, text = self.chat("Hi", **more).problem
                self.assertEqual(status, 503)
                self.assertIn("There is no language model at", text)
        self.assertEqual(self.request("GET", "/v1/models").status, 503)

    def test_an_error_in_the_middle(self):
        fake = self.model("Hello there")
        fake.finish = None
        self.app_with(fake)
        self.assertEqual(self.chat("Hi").status, 500)
        events = self.events(self.chat("Hi", stream=True))
        self.assertIn("stopped in the middle", events[-1]["error"]["message"])

    def test_hanging_up(self):
        fake = self.model("One two three")
        fake.pause = threading.Event()
        self.app_with(fake)
        body = {"messages": [{"role": "user", "content": "Hi"}], "stream": True}
        response = self.send("POST", "/v1/chat/completions", body)
        while b"One" not in response.readline():
            pass
        response.close()
        self.connection.close()
        self.assertTrue(fake.noticed.wait(5))
        wait_until(lambda: not self.app.server.connections)

    def test_too_many(self):
        fake = self.model("One two")
        fake.pause = threading.Event()
        self.app_with(fake)
        body = {"messages": [{"role": "user", "content": "Hi"}], "stream": True}
        waiting = [self.send("POST", "/v1/chat/completions", body) for _ in range(4)]
        self.assertEqual(self.chat("Hi").status, 429)
        fake.pause.set()
        for response in waiting:
            self.assertIn(b"[DONE]", response.read())

        def works():
            return self.chat("Hi").status == 200

        wait_until(works)


class Remembering(ApiCase):
    """The model reads about the tools only once, also if several apps use it."""

    def setUp(self):
        super().setUp()
        self.fake = self.model("Hello")
        self.task = 0
        self.files = set()
        self.fake.pages.update(
            {
                "/apply-template": lambda body: (200, {"prompt": self.render(body)}),
                "/completion": lambda _: (200, {"stop": True}),
                "/slots": lambda _: (200, [{"id": 0, "id_task": self.task}]),
                "/slots/0?action=save": lambda body: self.save(body["filename"]),
                "/slots/0?action=restore": lambda body: self.restore(body["filename"]),
            }
        )
        patch = mock.patch("hallway.chat.agent.WORTH_SECONDS", 0)
        patch.start()
        self.addCleanup(patch.stop)

    @staticmethod
    def render(body):
        return "".join(f"<{m['role']}>{m['content']}\n" for m in body["messages"])

    def save(self, name):
        self.files.add(name)
        return 200, {"n_saved": 9}

    def restore(self, name):
        return (200, {"n_restored": 9}) if name in self.files else (400, {})

    def app_with(self, *tools, home):
        app = Hallway("test", calls_per_minute=0, model=self.fake.url, home=home, plugins=())
        app.tools.add(*tools)
        return self.serve(app)

    def done(self, *messages, **more):
        """Ask something. Returns what has happened to the files."""
        self.fake.requests.clear()
        messages = [{"role": "user", "content": m} if isinstance(m, str) else m for m in messages]
        body = {"messages": messages, **more}
        self.assertEqual(self.request("POST", "/v1/chat/completions", body).status, 200)
        paths = [path for path, _, _ in self.fake.requests]
        self.assertEqual(paths[-1], "/v1/chat/completions")
        return [path.partition("=")[2] for path in paths if "/slots/0" in path]

    def test_only_once(self):
        self.app_with(home=self.tempdir())
        self.assertEqual(self.done("Hi"), ["save"])
        self.assertEqual(self.done("Something else"), [])
        self.task += 1  # Somebody else has used the model.
        self.assertEqual(self.done("Hi"), ["restore"])
        self.assertEqual(self.done("Without tools", tool_choice="none"), [])

    def test_what_an_app_says_first(self):
        """It may contain the time. Then no file is worth it."""
        self.app_with(home=self.tempdir())
        for minute in range(20):
            now = {"role": "system", "content": f"It is 10:{minute:02}."}
            self.assertEqual(self.done(now, "Hi"), [])
        self.assertEqual(self.done(now, "Hi"), ["save"])
        first = {"role": "system", "content": "It is 10:00."}
        self.assertEqual(self.done(first, "Hi"), [])  # which was forgotten since
        tools = [{"type": "function", "function": {"name": "wave"}}]
        self.assertEqual(self.done("Hi", tools=tools), [])
        self.assertEqual(self.done("Hi", tools=tools), ["save"])

    def test_without_a_home(self):
        self.app_with(home=None)
        self.assertEqual(self.done("Hi"), [])
        self.assertEqual([path for path, _, _ in self.fake.requests], ["/v1/chat/completions"])


class Approvals(ApiCase):
    """Who decides what a model may change."""

    def test_harmless(self):
        cases = [
            ({}, False),
            ({"readOnlyHint": True}, True),
            ({"destructiveHint": False}, False),
            ({"destructiveHint": False, "openWorldHint": False}, True),
        ]
        for hints, expected in cases:
            with self.subTest(str(hints)):
                self.assertEqual(is_harmless({"annotations": hints}), expected)

    def test_always(self):
        """What was allowed once and for all is remembered in the settings."""
        home = self.tempdir()
        app = Hallway.from_home(home)
        answers = [YES, NO, ALWAYS]
        approval = Approval(app.chat, ask=lambda _: answers.pop(0))
        wanted = Call("lamp", {"on": True})
        self.assertEqual([approval(wanted, {}) for _ in range(4)], [True, False, True, True])
        with open(os.path.join(home, "config.json"), encoding="utf-8") as file:
            self.assertEqual(json.load(file), {"chat": {"allow": ["lamp"]}})
        self.assertTrue(Approval(Hallway.from_home(home).chat)(wanted, {}))

    def phone(self, script):
        """A phone whose user does what the script says with ``$@``."""
        return pretend_programs(
            self,
            termux_notification=script,
            termux_notification_remove='echo "$1" >> $TMPDIR/removed',
        )

    def test_notification(self):
        """The buttons run a command in Termux, which writes the answer into a file."""
        press = """
            wanted=%s
            while [ $# -gt 0 ]; do
                [ "$1" = "$wanted" ] && sh -c "$2"
                shift
            done
        """
        for button, expected in (
            ("--button1-action", "Yes"),
            ("--button3-action", "No"),
            ("--on-delete", None),
        ):
            with self.subTest(button):
                folder = self.phone(press % button)
                answer = question.ask("May I?", "It's a $test", ["Yes", "Always", "No"])
                self.assertEqual(answer, expected)
                left = [name for name in os.listdir(folder) if name.startswith("hallway-")]
                self.assertEqual(left, [])
                self.assertIn("removed", os.listdir(folder))

    def test_notification_without_an_answer(self):
        self.phone("exit 0")
        begun = time.monotonic()
        self.assertIsNone(question.ask("May I?", "x", ["Yes"], seconds=0.4))
        self.assertLess(time.monotonic() - begun, 3)
        cancel = CancelToken()
        cancel.cancel("enough")
        with self.assertRaises(RequestCancelled):
            question.ask("May I?", "x", ["Yes"], cancel=cancel)
        with self.assertRaises(ValueError):
            question.ask("May I?", "x", ["1", "2", "3", "4"])

    def test_approval_by_notification(self):
        self.phone('while [ "$1" != --button1-action ]; do shift; done; sh -c "$2"')
        settings = Hallway("test").chat
        self.assertTrue(Approval(settings)(Call("lamp", {"on": True}), {}))
        self.phone("echo broken >&2; exit 1")
        settings.allow = ["door"]
        answer = Approval(settings)(Call("lamp", {"on": True}), {})
        self.assertIn("hallway config chat.allow door,lamp", answer)


if __name__ == "__main__":
    unittest.main()
