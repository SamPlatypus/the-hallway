"""Steps that a language model answers, and plugins that use what the server offers."""

from __future__ import annotations

import json
import os
import sqlite3
import textwrap
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from hallway import Hallway, Limits, LocalModel, TextPrompt, ToolError
from hallway.device import model as models
from hallway.errors import CannotAsk, ConfigError, RequestCancelled, RpcError
from hallway.sandbox.needs import Needs
from hallway.sandbox.pool import Sandbox, SandboxLimits
from hallway.server.cancel import CancelToken
from hallway.server.clock import Clock

from .support import ServerCase, in_thread, wait_until


class FakeModel:
    """Speaks the part of llama-server's protocol that matters here."""

    def __init__(self, port=0):
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                page = outer.pages.get(self.path, (404, {}))
                self.show(page(None) if callable(page) else page)

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                outer.requests.append((self.path, dict(self.headers), body))
                page = outer.pages.get(self.path)
                if page is not None:
                    self.show(page(body) if callable(page) else page)
                elif self.path in ("/apply-template", "/tokenize") or "/slots/" in self.path:
                    outer.requests.pop()
                    self.show((404, {}))  # as from other servers than llama.cpp
                else:
                    outer.answer(self, body)

            def show(self, found):
                status, page = found
                data = page if isinstance(page, bytes) else json.dumps(page).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *_):
                pass

        #: What it was asked: path, headers and body.
        self.requests = []
        #: What else it offers: by path, a status and what it answers. Or a function
        #: that gets the body and returns both.
        self.pages = {}
        #: What it says, one after the other. The last one is repeated.
        self.answers = ["Hello"]
        #: Set to let it wait after the first piece.
        self.pause = None
        self.status = None
        self.finish = "stop"
        self.noticed = threading.Event()
        #: How many answers are complete.
        self.finished = 0
        self.server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, args=(0.02,))
        self.thread.start()

    def stop(self):
        if self.pause is not None:
            self.pause.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def asked(self):
        """The last message of each question."""
        return [body["messages"][-1]["content"] for _, _, body in self.requests]

    def answer(self, handler, body):
        if "messages" in body and body["messages"][-1]["content"] == "silence":
            self.pause.wait(5)
            return
        if self.status is not None:
            status, error = self.status
            data = error if isinstance(error, bytes) else json.dumps({"error": error}).encode()
            handler.send_response(status)
            handler.send_header("Content-Length", str(len(data)))
            handler.end_headers()
            handler.wfile.write(data)
            return
        # A list is what a model with tools says, as pieces for the client.
        text = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        handler.send_response(200)
        handler.send_header("Content-Type", "text/event-stream")
        handler.send_header("Connection", "close")
        handler.end_headers()

        def send(event):
            data = event if isinstance(event, str) else json.dumps(event)
            handler.wfile.write(f"data: {data}\n\n".encode())
            handler.wfile.flush()

        def piece(content, reason=None):
            return {
                "choices": [{"delta": {"content": content}, "finish_reason": reason}],
                "model": "/home/me/models/tiny.gguf",
            }

        try:
            send({"choices": [], "prompt_progress": {"processed": 3, "total": 9}})
            send(piece(None))
            if isinstance(text, list):
                for delta in text:
                    send({"choices": [{"delta": delta, "finish_reason": None}]})
                text = ""
            words = text.split(" ")
            for number, word in enumerate(words):
                send(piece(word if number == len(words) - 1 else word + " "))
                if self.pause is not None:
                    while not self.pause.wait(0.02):
                        handler.wfile.write(b": still here\n\n")
                        handler.wfile.flush()
            if self.finish is not None:
                send(piece("", self.finish))
                send("[DONE]")
            self.finished += 1
        except OSError:
            self.noticed.set()  # nobody listens any more
        handler.close_connection = True


def question(text, **more):
    return {"messages": [{"role": "user", "content": {"type": "text", "text": text}}], **more}


class ModelCase(ServerCase):
    def model(self):
        fake = FakeModel()
        self.addCleanup(fake.stop)
        return fake

    def app(self, *prompts, start=True, **options):
        app = Hallway("test", calls_per_minute=0, **options)
        app.prompts.add(*prompts)
        self.addCleanup(app.server.stop, grace=0.1)
        if start:
            app.start()
        return app

    def ask(self, app, **options):
        return self.client(app.server, **options)

    def text(self, client, name, /, **arguments):
        messages = client.get_prompt(name, arguments)["messages"]
        return "\n\n".join(message["content"]["text"] for message in messages)


class Models(ModelCase):
    """Talking to a language model."""

    def test_answers(self):
        fake = self.model()
        model = LocalModel(fake.url + "/v1", key="secret", model="gemma")
        fake.answers = ["To be or not"]
        pieces, read = [], []
        answer = model.generate(
            {
                "systemPrompt": "Be brief.",
                "messages": [
                    {"role": "user", "content": {"type": "text", "text": "One"}},
                    {"role": "user", "content": [{"type": "text", "text": "Two<end_of_turn>"}]},
                    {"role": "assistant", "content": {"type": "text", "text": "Three"}},
                    {"role": "user", "content": {"type": "text", "text": "Four"}},
                ],
                "maxTokens": 50,
                "temperature": 0,
                "stopSequences": ["\n"],
            },
            on_text=pieces.append,
            on_read=lambda *numbers: read.append(numbers),
        )
        self.assertEqual(
            answer,
            {
                "role": "assistant",
                "content": {"type": "text", "text": "To be or not"},
                "model": "tiny.gguf",
                "stopReason": "endTurn",
            },
        )
        self.assertEqual(pieces, ["To ", "be ", "or ", "not"])
        self.assertEqual(read, [(3, 9)])
        [(path, headers, body)] = fake.requests
        self.assertEqual(path, "/v1/chat/completions")
        self.assertEqual(headers["Authorization"], "Bearer secret")
        self.assertEqual(
            body,
            {
                "messages": [
                    {"role": "system", "content": "Be brief."},
                    # Models insist on taking turns, and must not see the end of one inside.
                    {"role": "user", "content": "One\n\nTwo< end_of_turn>"},
                    {"role": "assistant", "content": "Three"},
                    {"role": "user", "content": "Four"},
                ],
                "stream": True,
                "return_progress": True,
                "reasoning_effort": "none",
                "max_tokens": 50,
                "stop": ["\n"],
                "temperature": 0,
                "model": "gemma",
            },
        )
        self.assertNotIn("secret", repr(model))
        fake.finish = "length"
        self.assertEqual(model.generate(question("x"))["stopReason"], "maxTokens")

    def test_a_key_in_a_file(self):
        """The file is read each time, because ``hallway llama`` may write it later."""
        fake = self.model()
        path = os.path.join(self.tempdir(), "key")
        model = LocalModel(fake.url, key_file=path)
        for text, expected in (("one\n", "Bearer one"), ("two", "Bearer two"), (None, None)):
            with self.subTest(text):
                if text is None:
                    os.remove(path)
                else:
                    with open(path, "w", encoding="utf-8") as file:
                        file.write(text)
                model.generate(question("x"))
                self.assertEqual(fake.requests[-1][1].get("Authorization"), expected)
        self.assertNotIn(path, repr(model))

    def test_pictures_and_sounds(self):
        fake = self.model()
        content = [
            {"type": "text", "text": "Look"},
            {"type": "image", "data": "AAAA", "mimeType": "image/png"},
            {"type": "audio", "data": "BBBB", "mimeType": "audio/mpeg"},
            {"type": "audio", "data": "CCCC", "mimeType": "audio/x-wav"},
        ]
        LocalModel(fake.url).generate({"messages": [{"role": "user", "content": content}]})
        self.assertEqual(
            fake.asked()[0],
            [
                {"type": "text", "text": "Look"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
                {"type": "input_audio", "input_audio": {"data": "BBBB", "format": "mp3"}},
                {"type": "input_audio", "input_audio": {"data": "CCCC", "format": "wav"}},
            ],
        )

    def test_choices(self):
        fake = self.model()
        fake.answers = ['"blue"', "I say blue"]
        params = question("Which?", metadata={"choices": ["red", "blue"]})
        model = LocalModel(fake.url)
        self.assertEqual(model.generate(params)["content"]["text"], "blue")
        self.assertEqual(model.generate(params)["content"]["text"], "I say blue")
        schema = fake.requests[0][2]["response_format"]["json_schema"]["schema"]
        self.assertEqual(schema, {"type": "string", "enum": ["red", "blue"]})

    def test_what_goes_wrong(self):
        fake = self.model()
        model = LocalModel(fake.url)
        too_long = {
            "type": "exceed_context_size_error",
            "message": "…",
            "n_prompt_tokens": 3009,
            "n_ctx": 2048,
        }
        for status, error, expected in (
            (400, too_long, "too long for the language model: 3009 tokens, but there is only room"),
            (503, {"message": "Loading model"}, "is not ready yet"),
            (401, {"message": "Invalid API Key"}, "needs a key"),
            (500, {"message": "broken"}, r"refuses to answer \(500\): broken"),
            (404, b"<html>nothing here", r"refuses to answer \(404\): <html>nothing here"),
            (200, b"", "has stopped in the middle"),
        ):
            fake.status = (status, error)
            with self.subTest(status), self.assertRaisesRegex(ToolError, expected):
                model.generate(question("x"))
        fake.status = (200, b'data: {"error": {"message": "out of memory"}}\n\n')
        with self.assertRaisesRegex(ToolError, "out of memory"):
            model.generate(question("x"))
        fake.status = None
        fake.finish = None
        with self.assertRaisesRegex(ToolError, "has stopped in the middle of its answer"):
            model.generate(question("x"))
        fake.pause = threading.Event()
        impatient = LocalModel(fake.url, seconds=0.2)
        with self.assertRaisesRegex(ToolError, "has said nothing for 0.2 seconds"):
            impatient.generate(question("silence"))

    def test_nobody_is_there(self):
        fake = self.model()
        url = fake.url
        fake.stop()
        with self.assertRaisesRegex(CannotAsk, f"no language model at {url}. Start it with"):
            LocalModel(url).generate(question("x"))
        with self.assertRaisesRegex(ToolError, "is in the internet"):
            LocalModel("http://93.184.216.34:80").generate(question("x"))
        with self.assertRaises(ConfigError):
            LocalModel("ftp://127.0.0.1")

    def test_cancelled(self):
        fake = self.model()
        fake.answers = ["one two three"]
        fake.pause = threading.Event()
        cancel = CancelToken()
        started = threading.Event()

        def work():
            with self.assertRaises(RequestCancelled):
                LocalModel(fake.url).generate(
                    question("x"), cancel=cancel, on_text=lambda _: started.set()
                )

        wait = in_thread(work)
        self.assertTrue(started.wait(5))
        cancel.cancel("enough")
        wait()
        # The model learns about it as well, and stops working.
        self.assertTrue(fake.noticed.wait(5))


CHAIN = """\
{% step facts max_tokens=50 temperature=0 system="Be brief." %}
List facts about {{ topic }}.
{% endstep %}
{% step title %}
Find a title for: {{ facts }}
{% endstep %}
# {{ title }}

Write about these facts:
{{ facts }}
"""


class Chains(ModelCase):
    def sampler(self, *answers):
        """A client whose own model gives these answers, and what it was asked."""
        asked = []
        left = list(answers)

        def sample(params):
            asked.append(params)
            text = left.pop(0)
            return {"role": "assistant", "model": "m", "content": {"type": "text", "text": text}}

        return sample, asked

    EXPECTED = "# Tides\n\nWrite about these facts:\nWater moves."

    def test_with_the_model_of_the_server(self):
        fake = self.model()
        fake.answers = [" Water moves.\n", "Tides"]
        app = self.app(TextPrompt("write", CHAIN), model=fake.url)
        for protocol in ("modern", "legacy"):
            with self.subTest(protocol):
                fake.answers = [" Water moves.\n", "Tides"]
                fake.requests.clear()
                client = self.ask(app, protocol=protocol)
                self.assertEqual(self.text(client, "write", topic="tides"), self.EXPECTED)
                self.assertEqual(
                    fake.asked(), ["List facts about tides.", "Find a title for: Water moves."]
                )
        body = fake.requests[0][2]
        self.assertEqual((body["max_tokens"], body["temperature"]), (50, 0.0))
        self.assertEqual(body["messages"][0], {"role": "system", "content": "Be brief."})
        self.assertEqual(fake.requests[1][2]["max_tokens"], 500)

    def test_with_the_model_of_the_client(self):
        app = self.app(TextPrompt("write", CHAIN))
        for protocol in ("modern", "legacy"):
            with self.subTest(protocol):
                sample, asked = self.sampler("Water moves.", "Tides")
                client = self.ask(app, protocol=protocol, on_sample=sample)
                self.assertEqual(self.text(client, "write", topic="tides"), self.EXPECTED)
                self.assertEqual(len(asked), 2)
                self.assertEqual(asked[0]["maxTokens"], 50)
                self.assertEqual(asked[0]["systemPrompt"], "Be brief.")

    def test_the_client_helps_if_the_model_is_not_running(self):
        fake = self.model()
        app = self.app(TextPrompt("write", CHAIN), model=fake.url)
        fake.stop()
        sample, asked = self.sampler("Water moves.", "Tides")
        client = self.ask(app, on_sample=sample)
        self.assertEqual(self.text(client, "write", topic="tides"), self.EXPECTED)
        self.assertEqual(len(asked), 2)
        self.assertIn("Step 1:", self.text(self.ask(app), "write", topic="tides"))

    def test_without_a_model(self):
        """Then the one that reads the prompt has to do all steps."""
        app = self.app(
            TextPrompt("write", CHAIN),
            TextPrompt(
                "decide",
                "{% step kind %}Which?{% endstep %}{% if kind == 'a' %}A{% endif %}",
            ),
            TextPrompt("talk", "{% step x %}One{% endstep %}Two{% assistant %}Three"),
            TextPrompt("last", "{% assistant %}Hi{% step x %}One{% endstep %}"),
        )
        client = self.ask(app)
        self.assertEqual(
            self.text(client, "write", topic="tides"),
            "Work in steps.\n\n"
            "Step 1:\nList facts about tides.\n\n"
            "Step 2:\nFind a title for: (your result of step 1)\n\n"
            "Then, as your answer:\n"
            "# (your result of step 2)\n\n"
            "Write about these facts:\n(your result of step 1)",
        )
        self.assertEqual(
            self.text(client, "talk"),
            "Work in steps.\n\nStep 1:\nOne\n\nThen, as your answer:\nTwo\n\nThree",
        )
        self.assertTrue(self.text(client, "last").endswith("Then, as your answer:"))
        with self.assertRaisesRegex(RpcError, "depends on the answer of a language model. Start"):
            client.get_prompt("decide")

    def test_choices(self):
        text = """\
{% step kind choices=["Question", "Complaint", "Order"] %}What is this: {{ text }}{% endstep %}
{% if kind == "Complaint" %}Apologise.{% else %}Answer the {{ kind|lower }}.{% endif %}"""
        fake = self.model()
        client = self.ask(self.app(TextPrompt("sort", text), model=fake.url))
        for said, expected in (
            ('"Complaint"', "Apologise."),
            ("  question. ", "Answer the question."),
            ("It is an order, not a question.", "Answer the order."),
        ):
            fake.answers = [said]
            with self.subTest(said):
                self.assertEqual(self.text(client, "sort", text="x"), expected)
        self.assertEqual(
            fake.asked()[0],
            "What is this: x\n\nAnswer with one of these: Question, Complaint, Order",
        )
        fake.answers = ["No idea"]
        with self.assertRaisesRegex(RpcError, "answer kind with one of Question, Complaint, Order"):
            self.text(client, "sort", text="x")

    def test_steps_in_a_loop(self):
        """A text that is too long for a small model is read piece by piece."""
        text = """\
{% set notes %}
{% for part in text|parts(200) %}
{% step summary %}Sum up: {{ part }}{% endstep %}
- {{ summary }}
{% endfor %}
{% endset %}
Sum up these notes:
{{ notes }}"""
        fake = self.model()
        fake.answers = ["one", "two", "three"]
        client = self.ask(self.app(TextPrompt("digest", text), model=fake.url))
        found = self.text(client, "digest", text="\n\n".join("x" * 90 for _ in range(6)))
        self.assertEqual(found, "Sum up these notes:\n- one\n- two\n- three")
        self.assertEqual(len(fake.requests), 3)

    def test_an_answer_is_not_asked_for_twice(self):
        """A modern client repeats the request with every answer of the user."""
        fake = self.model()
        fake.answers = ["first", "second", "third", "fourth"]
        app = self.app(model=fake.url)

        @app.prompt
        def plan(ctx):
            idea = ctx.sample("An idea?")
            if not ctx.confirm(f"Do you like {idea}?"):
                return "no"
            better = ctx.sample("A better one?")
            return f"{idea}, {better}, {ctx.ask('When?', day=str)['day']}"

        questions = []

        def answer(params):
            questions.append(params["message"])
            content = {"day": "today"} if "When" in params["message"] else {}
            return {"action": "accept", "content": content}

        for protocol in ("modern", "legacy"):
            with self.subTest(protocol):
                fake.answers = ["first", "second", "third", "fourth"]
                questions.clear()
                client = self.ask(app, protocol=protocol, on_elicit=answer)
                self.assertEqual(self.text(client, "plan"), "first, second, today")
                self.assertEqual(questions, ["Do you like first?", "When?"])

    def test_progress(self):
        fake = self.model()
        fake.answers = ["word " * 20]
        steps = []
        limits = Limits(progress_interval=0)
        app = self.app(TextPrompt("write", CHAIN), model=fake.url, limits=limits)
        client = self.ask(app)
        with mock.patch.object(models, "_REPORT_SECONDS", 0.0):
            client.get_prompt("write", {"topic": "x"}, on_progress=lambda *step: steps.append(step))
        values = [value for value, _, _ in steps]
        messages = [message for _, _, message in steps]
        self.assertEqual(values, sorted(set(values)))  # it only ever grows
        self.assertEqual(messages[0], "facts ...")
        self.assertTrue(any("has written" in message for message in messages), messages)
        self.assertEqual(steps[messages.index("title ...")][0], 2)

    def test_tools_can_ask_the_model(self):
        fake = self.model()
        fake.answers = ["42"]
        app = self.app(model=fake.url)

        @app.tool
        def think(ctx) -> str:
            return ctx.sample("Why?", system="Be brief.") if ctx.can_sample else "cannot"

        client = self.ask(app)
        self.assertEqual(client.call_tool("think")["content"][0]["text"], "42")
        self.assertEqual(self.ask(self.app()).capabilities["prompts"], {"listChanged": True})

    def test_a_chain_of_prompts(self):
        fake = self.model()
        fake.answers = ["inner", "outer"]
        first = TextPrompt("first", "{% step x %}A {{ a }}{% endstep %}<{{ x }}>")
        second = TextPrompt(
            "second", "{% step x %}{% include 'first' a='b' %}{% endstep %}({{ x }})"
        )
        client = self.ask(self.app(first, second, model=fake.url))
        self.assertEqual(self.text(client, "second"), "(outer)")
        self.assertEqual(fake.asked(), ["A b", "<inner>"])

    def test_the_time_of_the_model_does_not_count(self):
        fake = self.model()

        def slowly(body_of_answer):
            def answer(outer, handler, body):
                time.sleep(0.4)
                body_of_answer(outer, handler, body)

            return answer

        app = self.app(
            TextPrompt("slow", "{% step x %}A{% endstep %}{{ x }}", timeout=0.2), model=fake.url
        )
        with mock.patch.object(FakeModel, "answer", slowly(FakeModel.answer)):
            self.assertEqual(self.text(self.ask(app), "slow"), "Hello")


class Clocks(unittest.TestCase):
    def test_stands_still(self):
        clock = Clock()
        before = clock.now()
        clock.pause()
        clock.pause()  # two wait at the same time
        time.sleep(0.05)
        self.assertLess(clock.now() - before, 0.04)
        clock.resume()
        time.sleep(0.02)
        clock.resume()
        self.assertLess(clock.now() - before, 0.04)
        self.assertGreater(clock.stood, 0.06)
        time.sleep(0.02)
        self.assertGreater(clock.now() - before, 0.015)


class Plugins(ModelCase):
    """What a plugin may use, and that it has to say so."""

    isolate = True

    def setUp(self):
        super().setUp()
        self.home = os.path.join(os.path.realpath(self.tempdir()), "home")

    def write(self, name, source):
        path = os.path.join(self.home, "plugins", name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as file:
            file.write("from hallway import *\n" + textwrap.dedent(source))

    def start(self, *prompts, processes=3, **options):
        sandbox = Sandbox(SandboxLimits(max_processes=processes), isolate=self.isolate)
        app = self.app(*prompts, home=self.home, sandbox=sandbox, **options)
        app.resource("notes://{name}")(lambda name: f"about {name}" if name != "lost" else None)
        app.tool(name="add", read_only=True)(lambda a, b=1: {"sum": int(a) + int(b)})
        app.tool(name="clear")(lambda: "cleared")
        return app

    def run_tool(self, client, name, **arguments):
        return client.call_tool(name, arguments)["content"][0]["text"]

    def test_uses(self):
        self.write(
            "demo.py",
            """
            NEEDS = {
                "resources": ["notes://*"],
                "tools": ["add", "clear"],
                "prompts": True,
            }

            @tool
            def use(ctx) -> list:
                first = ctx.call("add", a=1, b=2)
                text = ctx.fill("greet", name="Ada")
                note = ctx.read("notes://milk")
                return [first.data["sum"], str(first), text, note, ctx.call("clear")]

            @tool(read_only=True)
            def harmless(ctx) -> str:
                return ctx.call("clear")

            @tool
            def fails(ctx, how: str):
                try:
                    if how == "lost":
                        ctx.read("notes://lost")
                    if how == "wrong":
                        ctx.call("add")
                except NotFound as error:
                    return f"not found: {error}"
                except ToolError as error:
                    return f"error: {error}"

            @resource("sum://{a}")
            def total(ctx, a: int):
                return ctx.call("add", a=a, b=a).data

            @prompt
            def plan(ctx, day: str):
                return [User(ctx.read(f"notes://{day}")), Assistant("ok")]
            """,
        )
        app = self.start(TextPrompt("greet", "Hello {{ name }}!"))
        client = self.ask(app)
        result = client.call_tool("use")["structuredContent"]
        self.assertEqual(result, [3, '{"sum": 3}', "Hello Ada!", "about milk", "cleared"])
        self.assertIn("clear may change something", self.run_tool(client, "harmless"))
        self.assertIn("not found: ", self.run_tool(client, "fails", how="lost"))
        self.assertIn("error: The arguments for add", self.run_tool(client, "fails", how="wrong"))
        self.assertEqual(json.loads(client.read_resource("sum://4")[0]["text"]), {"sum": 8})
        self.assertEqual(self.text(client, "plan", day="Monday"), "about Monday\n\nok")

    def test_data(self):
        """A tool can give a prompt more than a model needs to see."""
        self.write(
            "books.py",
            """
            NEEDS = {"tools": ["books", "query_database"]}
            BOOKS = [{"title": "Emma", "pages": 474}, {"title": "Dune", "pages": 658}]

            @tool(read_only=True)
            def books(ctx) -> Reply:
                for_whom = "data" if ctx.wants_data else "a model"
                return Reply(f"Emma, Dune (for {for_whom})", data=BOOKS)

            @tool(read_only=True)
            def pages(ctx) -> int:
                rows = ctx.call("query_database", sql="SELECT id FROM t").data
                return sum(book["pages"] for book in ctx.call("books").data) + rows[-1]["id"]
            """,
        )
        path = os.path.join(self.tempdir(), "numbers.db")
        with sqlite3.connect(path) as db:
            db.executescript("CREATE TABLE t (id INTEGER); INSERT INTO t VALUES (1), (2);")
        db.close()
        text = "{{ call('books') }}: {{ call('books')|map('title')|join('+') }}"
        app = self.start(TextPrompt("list", text))
        app.share.database(path)
        client = self.ask(app)
        self.assertEqual(self.text(client, "list"), "Emma, Dune (for data): Emma+Dune")
        self.assertEqual(self.run_tool(client, "pages"), "1134")
        found = client.call_tool("books")
        self.assertEqual({*found} - {"_meta"}, {"content", "isError", "resultType"})
        self.assertEqual(found["content"][0]["text"], "Emma, Dune (for a model)")
        listed = {tool["name"]: tool for tool in client.list_tools()}
        self.assertNotIn("outputSchema", listed["books"])

    def test_what_was_not_declared(self):
        self.write(
            "shy.py",
            """
            NEEDS = {"tools": ["add*"]}

            @tool
            def use(ctx, kind: str) -> str:
                if kind == "tool":
                    return ctx.call("clear")
                if kind == "resource":
                    return ctx.read("notes://x")
                if kind == "prompt":
                    return ctx.fill("greet")
                return ctx.call("add", a=1)
            """,
        )
        client = self.ask(self.start(TextPrompt("greet", "Hello")))
        self.assertIn('"sum": 2', self.run_tool(client, "use", kind="allowed"))
        for kind, key in (("tool", "clear"), ("resource", "notes://x"), ("prompt", "greet")):
            with self.subTest(kind):
                text = self.run_tool(client, "use", kind=kind)
                self.assertIn(f"may not use the {kind} {key}. If it should, write", text)
                self.assertIn(f'NEEDS = {{"{kind}s": ["{key}"]}}', text)

    def test_files(self):
        self.write(
            "peek.py",
            """
            NEEDS = {"resources": ["notes/*"]}

            @tool
            def peek(ctx, path: str) -> str:
                return ctx.read(path)
            """,
        )
        app = self.start()
        for name in ("notes", "work"):
            folder = os.path.join(self.home, "data", name)
            os.makedirs(folder)
            with open(os.path.join(folder, "todo.md"), "w", encoding="utf-8") as file:
                file.write(f"in {name}")
            app.share.folder(folder)
        client = self.ask(app)
        self.assertEqual(self.run_tool(client, "peek", path="notes/todo.md"), "in notes")
        for path in ("work/todo.md", "notes/../work/todo.md", "todo.md"):
            with self.subTest(path):
                text = self.run_tool(client, "peek", path=path)
                self.assertRegex(text, f"may not use the resource {path}|There is no {path}")

    def test_the_model(self):
        self.write(
            "demo.py",
            """
            @tool
            def think(ctx) -> str:
                try:
                    first = ctx.sample("One?")
                except CannotAsk as error:
                    return f"cannot: {error}"
                if ctx.confirm(f"Is it {first}?"):
                    return first + ctx.sample("Two?")
            """,
        )
        fake = self.model()
        fake.answers = ["a", "b", "c", "d"]
        app = self.start(model=fake.url)
        client = self.ask(app, on_elicit=lambda _: {"action": "accept", "content": {}})
        self.assertEqual(self.run_tool(client, "think"), "ab")
        fake.stop()
        self.assertIn("cannot: There is no language model at", self.run_tool(client, "think"))

    def test_waiting_for_others_does_not_count(self):
        self.write(
            "slow.py",
            """
            @tool(timeout=0.4)
            def asks(ctx) -> str:
                "The person takes longer than the tool may."
                ctx.ask("Well?", a=str)
                return f"{ctx.time_left > 0}"
            """,
        )
        app = self.start(TextPrompt("outer", "{{ call('asks') }}", timeout=0.4))
        app.tool(name="asks_inside", read_only=True, timeout=0.4)(
            lambda ctx: str(ctx.ask("Well?", a=str) is not None)
        )
        app.prompts.add(TextPrompt("outer2", "{{ call('asks_inside') }}", timeout=0.4))

        def think(_):
            time.sleep(0.8)
            return {"action": "accept", "content": {"a": "x"}}

        client = self.ask(app, protocol="legacy", on_elicit=think)
        waits = [
            in_thread(lambda: self.run_tool(client, "asks")),
            in_thread(lambda: self.text(client, "outer2")),
        ]
        self.assertIn("rue", waits[0]())
        self.assertIn("rue", waits[1]())

    def test_a_plugin_that_uses_itself(self):
        self.write(
            "self.py",
            """
            NEEDS = {"tools": True}

            @tool
            def factorial(ctx, n: int) -> int:
                if n < 2:
                    return 1
                return n * int(ctx.call("factorial", n=n - 1))
            """,
        )
        client = self.ask(self.start())
        self.assertEqual(self.run_tool(client, "factorial", n=4), "24")
        self.assertIn(
            "too many others already use each other", self.run_tool(client, "factorial", n=5)
        )
        self.assertEqual(self.run_tool(client, "factorial", n=3), "6")

    def test_more_processes_than_usual(self):
        """Nobody waits for a process while occupying one, but afterwards there are few again."""
        for number in range(4):
            self.write(
                f"p{number}.py",
                f"""
                NEEDS = {{"tools": True}}

                @tool
                def t{number}(ctx) -> str:
                    return "{number}" + (ctx.call("t{number + 1}") if {number} < 3 else "")
                """,
            )
        app = self.start(processes=1)
        client = self.ask(app)
        started = time.monotonic()
        self.assertEqual(self.run_tool(client, "t0"), "0123")
        self.assertEqual(self.run_tool(client, "t0"), "0123")
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(len(app.sandbox.status()), 1)

    def test_cancelled_while_it_uses_something(self):
        self.write(
            "demo.py",
            """
            NEEDS = {"tools": ["wait"]}

            @tool
            def use(ctx):
                return ctx.call("wait")

            @tool
            def quick():
                return "ok"
            """,
        )
        app = self.start()
        started = threading.Event()

        @app.tool
        def wait(ctx):
            started.set()
            while True:
                ctx.progress(1)
                time.sleep(0.01)

        client = self.ask(app)
        cancel = CancelToken()

        def work():
            with self.assertRaises((RequestCancelled, RpcError)):
                client.request("tools/call", {"name": "use", "arguments": {}}, cancel=cancel)

        done = in_thread(work)
        self.assertTrue(started.wait(5))
        cancel.cancel("enough")
        done()
        wait_until(lambda: not any(each["busy"] for each in app.sandbox.status()))
        self.assertEqual(self.run_tool(client, "quick"), "ok")


class PluginsInside(Plugins):
    """The same without processes of their own."""

    isolate = False

    def test_cancelled_while_it_uses_something(self):
        super().test_cancelled_while_it_uses_something()


class Rights(unittest.TestCase):
    def test_needs(self):
        needs = Needs({"resources": ["device://*", "a://b"], "tools": True, "prompts": []})
        self.assertEqual(
            needs.describe(),
            ["read resources of this server: device://*, a://b", "call tools of this server"],
        )
        self.assertEqual(needs.to_dict(), {"resources": ["device://*", "a://b"], "tools": True})
        needs.check_use("resource", "device://battery", "x")
        needs.check_use("resource", "a://b", "x")
        needs.check_use("tool", "anything", "x")
        needs.check_use("model", "", "x")
        for kind, key in (("resource", "a://bc"), ("resource", "device:/"), ("prompt", "a")):
            with self.subTest(key), self.assertRaises(ToolError):
                needs.check_use(kind, key, "x")
        self.assertEqual(Needs({"tools": "add"}).tools, ["add"])
        for wrong in ({"resources": [1]}, {"prompts": 5}):
            with self.subTest(wrong), self.assertRaisesRegex(ValueError, "NEEDS"):
                Needs(wrong)


if __name__ == "__main__":
    unittest.main()
