"""Stage 7: programs and requests to web services as tools, without writing code."""

from __future__ import annotations

import json
import os
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from hallway import ConfigError, ToolError
from hallway.connectors import program, web
from hallway.connectors.forms import MISSING, Arguments, Form, as_text, compiled, filled, forms_in
from hallway.connectors.openapi import MAX_REQUESTS, requests_in

from .support import SHELL, pretend_programs
from .test_07_connectors import ConnectorCase


class Forms(unittest.TestCase):
    def test_places(self):
        for text, values, expected in (
            ("PUT /light/{room}", {"room": "bath"}, "PUT /light/bath"),
            ("{a}{b}", {"a": 1, "b": 2.0}, "12"),
            ("{a}", {}, None),
            ("{a}", {"a": None}, None),
            ("{loud:--volume=100}", {"loud": True}, "--volume=100"),
            ("{loud:--volume=100}!", {}, "!"),
            ("{{a}} {a}", {"a": "x"}, "{a} x"),
            ('{"a": 1} {} { b } {5}', {}, '{"a": 1} {} { b } {5}'),
            ("", {}, ""),
            ("plain", {}, "plain"),
        ):
            with self.subTest(text):
                self.assertEqual(Form(text).fill(values), expected)
        self.assertEqual(Form("{a}").only.name, "a")
        self.assertIsNone(Form("{a}!").only)
        self.assertEqual([place.name for place in Form("{a} {{b}} {c:d}").places], ["a", "c"])

    def test_values_as_text(self):
        for value, text in (
            ("ä", "ä"),
            (5.0, "5"),
            (0.5, "0.5"),
            (True, "true"),
            (["a", 1, 2.0], "a,1,2"),
            ({"a": "ü"}, '{"a": "ü"}'),
            ([{"a": 1}], '[{"a": 1}]'),
        ):
            with self.subTest(value):
                self.assertEqual(as_text(value), text)

    def test_places_inside_of_objects(self):
        body = compiled({"on": "{on}", "text": "to {who}", "all": ["{x}", "{on}", 5], "n": None})
        self.assertEqual(
            filled(body, {"on": True, "who": "Ada"}),
            {"on": True, "text": "to Ada", "all": [True, 5], "n": None},
        )
        self.assertEqual(filled(body, {}), {"all": [5], "n": None})
        self.assertIs(filled(compiled("{x}"), {}), MISSING)
        self.assertEqual(repr(MISSING), "MISSING")
        self.assertEqual(len(forms_in(body)), 4)
        self.assertEqual(forms_in(5), [])

    def test_arguments(self):
        forms = [(Form("{a} {b:x}"), True), (Form("{c}"), False), (Form("{d}{e}"), True)]
        given = {
            "a": "What it is",
            "c": {"type": "integer", "minimum": 1},
            "d": {"enum": ["x", "y"], "default": "x"},
            "e": {"required": False, "format": "path"},
        }
        arguments = Arguments(forms, given)
        self.assertEqual(
            arguments.schema,
            {
                "type": "object",
                "properties": {
                    "a": {"type": "string", "description": "What it is"},
                    "b": {"type": "boolean"},
                    "c": {"type": "integer", "minimum": 1},
                    "d": {"enum": ["x", "y"], "default": "x"},
                    "e": {"type": "string"},
                },
                "required": ["a"],
                "additionalProperties": False,
            },
        )
        self.assertEqual(arguments.complete({"a": "1", "c": None}), {"a": "1", "d": "x"})
        with mock.patch.dict(os.environ, {"HOME": "/home/ada"}):
            self.assertEqual(arguments.complete({"e": "~/x"})["e"], "/home/ada/x")
        self.assertEqual(
            Arguments([(Form("{a}"), False)], {"a": {"required": True}}).schema["required"], ["a"]
        )
        with self.assertRaisesRegex(ConfigError, "no place for the argument x. Places: {a}"):
            Arguments([(Form("{a}"), True)], {"x": "?"})
        with self.assertRaisesRegex(ConfigError, "no place for the argument x. Places: none"):
            Arguments([], {"x": "?"})
        with self.assertRaisesRegex(ConfigError, "a needs a description or a JSON Schema"):
            Arguments([(Form("{a}"), True)], {"a": 5})


class Programs(ConnectorCase):
    def plugged(self, name="thing", **settings):
        """A client of a server into which this program is plugged."""
        app = self.app()
        app.connectors.plug(name, settings)
        return self.ask(app)

    def test_values_stay_inside_of_one_argument(self):
        client = self.plugged(
            "hello",
            run="echo Hello {name} [and {other}] [literal] {loud:!!!}",
            description="Greets",
            arguments={"name": "Who"},
            read_only=True,
        )
        [definition] = client.list_tools()
        self.assertEqual((definition["name"], definition["description"]), ("hello", "Greets"))
        self.assertEqual(definition["inputSchema"]["required"], ["name"])
        self.assertEqual(definition["inputSchema"]["properties"]["name"]["description"], "Who")
        self.assertTrue(definition["annotations"]["readOnlyHint"])
        for arguments, text in (
            ({"name": "Ada; ls $HOME `id`"}, "Hello Ada; ls $HOME `id` [literal]"),
            ({"name": "A", "other": "B", "loud": True}, "Hello A and B [literal] !!!"),
            ({"name": "-5"}, "Hello -5 [literal]"),
            ({"name": "-"}, "Hello - [literal]"),
        ):
            with self.subTest(arguments):
                self.assertEqual(self.text(client, "hello", **arguments), text)
        self.assertEqual(self.complaint(client, "hello", name="-n"), "name must not begin with -")
        self.assertIn("name", self.complaint(client, "hello"))

    def test_after_two_dashes_everything_is_a_value(self):
        client = self.plugged("say", run=["printf", "%s|", "--", "{text}"])
        self.assertEqual(self.text(client, "say", text="--help"), "--|--help|")

    def test_lists_and_input(self):
        each = {"type": "array", "items": {"type": "string"}}
        client = self.plugged("lister", run=["printf", "%s;", "{files}"], arguments={"files": each})
        self.assertEqual(self.text(client, "lister", files=["a b", "c"]), "a b;c;")
        client = self.plugged("counter", run=["wc", "-w"], input="{text}")
        self.assertEqual(self.text(client, "counter", text="a b c").strip(), "3")

    def test_paths(self):
        folder = self.tempdir()
        with open(os.path.join(folder, "here.txt"), "w"):
            pass
        about = {"folder": {"format": "path", "description": "A folder", "default": "~"}}
        client = self.plugged("where", run=["ls", "{folder}"], arguments=about)
        [definition] = client.list_tools()
        self.assertEqual(
            definition["inputSchema"]["properties"]["folder"],
            {"type": "string", "description": "A folder", "default": "~"},
        )
        with mock.patch.dict(os.environ, {"HOME": folder}):
            self.assertEqual(self.text(client, "where"), "here.txt")
        self.assertIn("failed", self.complaint(client, "where", folder="/no/such/folder"))

    def test_progress_and_failures(self):
        count = "for i in 1 2; do echo step $i >&2; done; exit $1"
        client = self.plugged("steps", run=["sh", "-c", count, "sh", "{code}"])
        seen = []
        result = client.call_tool(
            "steps", {"code": "0"}, on_progress=lambda *what: seen.append(what)
        )
        self.assertEqual(result["content"][0]["text"], "Done.")
        self.assertEqual([each[2] for each in seen], ["step 1", "step 2"])
        self.assertEqual(self.complaint(client, "steps", code="4"), "sh failed (4): step 1\nstep 2")

    def test_time_limit(self):
        client = self.plugged("nap", run="sleep {seconds}", timeout=0.2)
        started = time.monotonic()
        self.assertEqual(
            self.complaint(client, "nap", seconds="9"), "sleep was ended after 0.2 seconds."
        )
        self.assertLess(time.monotonic() - started, 5)

    def test_what_is_not_text(self):
        path = os.path.join(self.tempdir(), "x")
        for data, block in (
            (b"\x89PNG\r\n\x1a\n123", {"type": "image", "mimeType": "image/png"}),
            (b"a\0b", {"type": "text"}),
        ):
            with open(path, "wb") as file:
                file.write(data)
            client = self.plugged("show", run=["cat", path])
            [found] = client.call_tool("show", {})["content"]
            self.assertLessEqual(block.items(), found.items())
        self.assertIn("3 bytes that are not text", found["text"])

    def test_variables_and_folder(self):
        folder = os.path.realpath(self.tempdir())
        with mock.patch.dict(os.environ, {"MY_KEY": "sesame"}):
            client = self.plugged(
                "tell", run=["sh", "-c", 'echo "$KEY $PWD"'], env={"KEY": "$MY_KEY"}, cwd=folder
            )
            self.assertEqual(self.text(client, "tell"), f"sesame {folder}")
        client = self.plugged("lost", run="ls", cwd="/no/such/folder")
        self.assertEqual(self.complaint(client, "lost"), "there is no folder /no/such/folder")

    def test_programs_that_are_missing(self):
        app = self.app()
        app.connectors.plug("missing", {"run": "no-such-program {x}"})
        client = self.ask(app)
        self.assertEqual(
            self.complaint(client, "missing", x="1"),
            "missing cannot be used: there is no program no-such-program",
        )
        path = os.path.join(self.tempdir(), "tool.sh")
        with open(path, "w") as file:
            file.write(f"#!{SHELL}\n")
        app.connectors.plug("locked", {"run": path})
        self.assertIn(f"Allow it with: chmod +x {path}", self.complaint(client, "locked"))

    def test_names_with_dashes(self):
        """Like all tools, it has none, because models get those wrong."""
        client = self.plugged("my-tool", run="echo hi")
        self.assertEqual(self.names(client), ["my_tool"])

    def test_mistakes(self):
        for settings, problem in (
            ({"run": "sh -c 'echo {x}'"}, "after -c could run anything"),
            ({"run": "bash -lc 'echo {x}'"}, "after -lc could run anything"),
            ({"run": ["python3", "-c", "print('{x}')"]}, "after -c could run anything"),
            ({"run": "node -e '{x}'"}, "after -e could run anything"),
            ({"run": "{x} y"}, "cannot depend on a model"),
            ({"run": "echo 'x"}, "run cannot be understood"),
            ({"run": []}, "has to begin with the name of a program"),
            ({"run": ""}, "has to begin with the name of a program"),
            ({"run": "echo", "arguments": {"x": "y"}}, "no place for the argument x"),
            ({"run": "echo", "colour": 1}, "there is no setting colour"),
        ):
            with self.subTest(settings), self.assertRaisesRegex(ConfigError, problem):
                self.app(start=False).connectors.plug("bad", settings)
        # A script of one's own may well get values as its arguments.
        program.Program(run=["sh", "-c", 'echo "$1"', "sh", "{x}"])

    def test_groups(self):
        made = program.Program(run="ffmpeg -i {file} [-ss {start}] [-t {length}] {result}")
        made._path = "ffmpeg"
        for values, expected in (
            ({}, "ffmpeg -i a b"),
            ({"start": 5}, "ffmpeg -i a -ss 5 b"),
            ({"start": 5, "length": 7.0}, "ffmpeg -i a -ss 5 -t 7 b"),
        ):
            given = {"file": "a", "result": "b", **values}
            self.assertEqual(" ".join(made.command(given)), expected)
        with self.assertRaisesRegex(ToolError, "result is missing"):
            made.command({"file": "a"})
        listed = program.Program(run=["x", ["-a", "{a}"], "b"])
        listed._path = "x"
        self.assertEqual(listed.command({}), ["x", "b"])
        self.assertEqual(listed.command({"a": 1}), ["x", "-a", "1", "b"])

    def test_playing_music(self):
        """The example in the documentation."""
        log = os.path.join(
            pretend_programs(self, termux_media_player='echo "$@" >> "$TMPDIR/log"'), "log"
        )
        about = {"file": {"format": "path", "description": "Which file"}}
        client = self.plugged("play", run="termux-media-player play {file}", arguments=about)
        self.assertEqual(self.text(client, "play", file="/music/a b.mp3"), "Done.")
        with open(log) as file:
            self.assertEqual(file.read(), "play /music/a b.mp3\n")


DOCUMENT = {
    "openapi": "3.0.2",
    "paths": {
        "/items/{item-id}": {
            "parameters": [
                {"name": "item-id", "in": "path", "required": True, "schema": {"type": "integer"}}
            ],
            "get": {
                "operationId": "read_item_items__item_id__get",
                "summary": "Read an item",
                "parameters": [
                    {
                        "name": "q",
                        "in": "query",
                        "description": "What to look for",
                        "schema": {"type": "string", "nullable": True},
                    },
                    {"$ref": "#/components/parameters/key"},
                    {"name": "x-trace", "in": "header", "schema": {"type": "string"}},
                ],
            },
            "delete": {"summary": "Delete an item"},
        },
        "/items": {
            "post": {
                "operationId": "create",
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {"schema": {"$ref": "#/components/schemas/Item"}}
                    },
                },
            }
        },
        "/note": {
            "post": {
                "operationId": "note",
                "requestBody": {"required": True, "content": {"text/plain": {}}},
            },
            "x-comment": "not an operation",
        },
        "/login": {
            "post": {
                "operationId": "log in",
                "requestBody": {
                    "content": {
                        "application/x-www-form-urlencoded": {
                            "schema": {"type": "object", "properties": {"name": {"type": "string"}}}
                        }
                    }
                },
            }
        },
    },
    "components": {
        "parameters": {
            "key": {
                "name": "x-key",
                "in": "header",
                "required": True,
                "schema": {"type": "string"},
            }
        },
        "schemas": {
            "Item": {
                "type": "object",
                "required": ["name"],
                "properties": {
                    "name": {"type": "string", "example": "x"},
                    "price": {"type": "number", "minimum": 0, "exclusiveMinimum": True},
                    "parent": {"$ref": "#/components/schemas/Item"},
                    "size": {"type": "string", "nullable": True, "enum": ["s", "l"]},
                },
            }
        },
    },
}


class Service(BaseHTTPRequestHandler):
    """A device in the network. Tells what it was sent, unless it knows something better."""

    protocol_version = "HTTP/1.1"
    answers = {
        "/openapi.json": ("application/json", json.dumps(DOCUMENT).encode()),
        "/state": (
            "application/json",
            b'{"attributes": {"brightness": 5, "name": "x"}, "list": [{"a": 1, "b": 2}, {"a": 3}]}',
        ),
        "/picture": ("image/png", b"\x89PNG\r\n\x1a\n123"),
        "/sound": ("audio/mpeg", b"ID3"),
        "/zip": ("application/zip", b"PK"),
        "/text": ("text/plain; charset=latin-1", "Grüße".encode("latin-1")),
        "/huge": ("text/plain", b"x" * (web.MAX_BYTES + 1)),
        "/nothing": ("text/plain", b""),
        "/broken.json": ("application/json", b"{"),
    }

    def log_message(self, *_):
        pass

    def do(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.server.seen.append((self.command, self.path, dict(self.headers), body))
        status = 200
        if self.path == "/slow":
            self.server.release.wait(5)
        if self.path in ("/secret", "/gone"):
            status = 403 if self.path == "/secret" else 404
            kind, data = "text/plain", b"go away"
        elif self.path in self.answers:
            kind, data = self.answers[self.path]
        else:
            found = {"method": self.command, "path": self.path, "body": body.decode()}
            kind, data = "application/json", json.dumps(found).encode()
        try:
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except OSError:
            pass  # the client did not want to wait

    do_GET = do_POST = do_PUT = do_DELETE = do


class WebServices(ConnectorCase):
    def setUp(self):
        super().setUp()
        self.device = ThreadingHTTPServer(("127.0.0.1", 0), Service)
        self.device.daemon_threads = True
        self.device.seen = []
        self.device.release = threading.Event()
        threading.Thread(target=self.device.serve_forever, args=(0.05,), daemon=True).start()
        self.addCleanup(self.device.server_close)
        self.addCleanup(self.device.shutdown)
        self.addCleanup(self.device.release.set)
        self.url = f"http://127.0.0.1:{self.device.server_port}"

    def plugged(self, name="lamp", **settings):
        app = self.app()
        app.connectors.plug(name, {"url": self.url, **settings})
        return self.ask(app)

    def echo(self, client, tool, /, **arguments):
        found = json.loads(self.text(client, tool, **arguments))
        return found["method"], found["path"], found["body"]

    def test_requests(self):
        client = self.plugged(
            headers={"Authorization": "Bearer 1"},
            requests={
                "switch": {
                    "request": "PUT /light/{room}?fade={fade}&now",
                    "json": {
                        "on": "{on}",
                        "level": "{level}",
                        "note": "by {who}",
                        "tags": ["{tag}"],
                    },
                    "description": "Turns a light on or off",
                    "arguments": {
                        "on": {"type": "boolean"},
                        "level": {"type": "integer", "required": False},
                        "who": {"type": "string", "default": "me"},
                        "tag": {"type": "string", "required": False},
                        "room": "Which room",
                    },
                    "headers": {"X-Tag": "{tag}"},
                },
                "state": "GET /state/{room}",
                "form": {"request": "POST /form", "form": {"a": "{a}", "b": "{b}"}},
                "say": {"request": "/say", "text": "Hello {name}"},
                "raw": {"request": "/raw", "json": "{data}"},
                "erase": "DELETE /all",
            },
        )
        tools = {each["name"]: each for each in client.list_tools()}
        switch = tools["lamp_switch"]
        self.assertEqual(switch["inputSchema"]["required"], ["room", "on"])
        self.assertEqual(switch["description"], "Turns a light on or off")
        self.assertTrue(switch["annotations"]["idempotentHint"])
        self.assertTrue(tools["lamp_state"]["annotations"]["readOnlyHint"])
        self.assertTrue(tools["lamp_erase"]["annotations"]["destructiveHint"])
        self.assertEqual(
            self.echo(client, "lamp_switch", room="../a/b c?x#y", on=True),
            (
                "PUT",
                "/light/..%2Fa%2Fb%20c%3Fx%23y?now",
                '{"on": true, "note": "by me", "tags": []}',
            ),
        )
        seen = self.device.seen[-1][2]
        self.assertEqual(
            (seen["Authorization"], seen["Content-Type"]), ("Bearer 1", "application/json")
        )
        self.assertNotIn("X-Tag", seen)
        self.assertEqual(
            self.echo(
                client, "lamp_switch", room="ü", on=False, level=5, tag="t\r\nA: b", fade="1 2&3"
            ),
            (
                "PUT",
                "/light/%C3%BC?fade=1+2%263&now",
                '{"on": false, "level": 5, "note": "by me", "tags": ["t\\r\\nA: b"]}',
            ),
        )
        self.assertEqual(self.device.seen[-1][2]["X-Tag"], "t A: b")
        self.assertEqual(
            self.complaint(client, "lamp_switch", room="..", on=True),
            ".. cannot be a part of an address",
        )
        self.assertEqual(self.echo(client, "lamp_state", room="a"), ("GET", "/state/a", ""))
        self.assertEqual(self.echo(client, "lamp_form", a="1 2"), ("POST", "/form", "a=1+2"))
        self.assertEqual(self.echo(client, "lamp_say", name="Ü"), ("POST", "/say", "Hello Ü"))
        self.assertEqual(self.echo(client, "lamp_raw", data="x"), ("POST", "/raw", '"x"'))
        self.assertEqual(self.echo(client, "lamp_erase"), ("DELETE", "/all", ""))
        self.assertEqual(self.device.seen[-1][2]["Content-Length"], "0")

    def test_answers(self):
        client = self.plugged(
            requests={
                **{
                    name: f"/{name}"
                    for name in ("picture", "sound", "zip", "text", "nothing", "state")
                },
                "name": {"request": "GET /state", "result": "attributes.name"},
                "some": {
                    "request": "GET /state",
                    "result": {"b": "attributes.brightness", "as": "list.*.a", "last": "list.-1.a"},
                },
                "listed": {"request": "GET /state", "result": ["attributes.name", "list.0"]},
            }
        )
        [picture] = client.call_tool("lamp_picture", {})["content"]
        self.assertEqual((picture["type"], picture["mimeType"]), ("image", "image/png"))
        [sound] = client.call_tool("lamp_sound", {})["content"]
        self.assertEqual((sound["type"], sound["mimeType"]), ("audio", "audio/mpeg"))
        self.assertIn("2 bytes of the type application/zip", self.text(client, "lamp_zip"))
        self.assertEqual(self.text(client, "lamp_text"), "Grüße")
        self.assertEqual(self.text(client, "lamp_nothing"), "Done.")
        self.assertEqual(json.loads(self.text(client, "lamp_state"))["attributes"]["name"], "x")
        self.assertEqual(self.text(client, "lamp_name"), "x")
        self.assertEqual(
            json.loads(self.text(client, "lamp_some")), {"b": 5, "as": [1, 3], "last": 3}
        )
        self.assertEqual(
            json.loads(self.text(client, "lamp_listed")), {"name": "x", "0": {"a": 1, "b": 2}}
        )

    def test_picking(self):
        data = {"a": [{"b": 1}, {"b": 2}], "c": {"x": {"d": 1}, "y": {"d": 2}}}
        for wanted, found in (
            ("a.*.b", [1, 2]),
            ("a.*", data["a"]),
            ("c.*.d", [1, 2]),
            ("a.5.b", None),
            ("a.b", None),
            ("c.x.d.e", None),
            ({"n": "a.0.b"}, {"n": 1}),
        ):
            with self.subTest(wanted):
                self.assertEqual(web.pick(data, wanted), found)

    def test_what_goes_wrong(self):
        client = self.plugged(
            timeout=0.3, requests={name: f"/{name}" for name in ("slow", "secret", "gone", "huge")}
        )
        started = time.monotonic()
        self.assertEqual(self.complaint(client, "lamp_slow"), "lamp did not answer in time")
        self.assertLess(time.monotonic() - started, 3)
        self.assertEqual(
            self.complaint(client, "lamp_secret"),
            "lamp refuses access to /secret (403 Forbidden): go away",
        )
        self.assertEqual(self.complaint(client, "lamp_gone"), "lamp has no /gone: go away")
        self.assertIn("has more than", self.complaint(client, "lamp_huge"))
        self.device.shutdown()
        self.device.server_close()
        self.assertIn("lamp cannot be reached", self.complaint(client, "lamp_gone"))

    def test_only_local_services(self):
        app = self.app()
        app.connectors.plug("far", {"url": "http://8.8.8.8", "requests": {"x": "/x"}})
        self.assertIn("is in the internet", self.complaint(self.ask(app), "far_x"))

    def test_mistakes(self):
        for requests, problem in (
            ({"x": "FETCH it"}, 'x: "request" has to look like: GET /state'),
            ({"x": {"request": "/a", "jsn": 1}}, "there is no detail jsn. Did you mean json?"),
            ({"x": {"request": "GET /a", "json": 1}}, "GET cannot send json"),
            ({"x": {"request": "/a", "json": 1, "text": "x"}}, "only one of json and text"),
            ({"x": {"request": "/a", "form": "x"}}, "form has to be an object"),
            ({"x": {}}, "has to look like"),
        ):
            with self.subTest(requests), self.assertRaisesRegex(ConfigError, problem):
                self.app(start=False).connectors.plug(
                    "bad", {"url": self.url, "requests": requests}
                )
        for url in ("ftp://127.0.0.1", f"{self.url}?a=1", "http://"):
            with self.subTest(url), self.assertRaises(ConfigError):
                web.WebService(url=url)

    def test_openapi(self):
        client = self.plugged("shop", openapi="/openapi.json", requests={"note": "GET /own"})
        self.wait_for_tools(client, 5)
        tools = {each["name"]: each["inputSchema"] for each in client.list_tools()}
        self.assertEqual(
            sorted(tools),
            [
                "shop_create",
                "shop_delete_items_item_id",
                "shop_log_in",
                "shop_note",
                "shop_read_item",
            ],
        )
        self.assertEqual(
            self.echo(client, "shop_read_item", item_id="5", x_key="k\r\nEvil: 1", q="é"),
            ("GET", "/items/5?q=%C3%A9", ""),
        )
        self.assertEqual(self.device.seen[-1][2]["x-key"], "k Evil: 1")
        self.assertEqual(
            self.echo(client, "shop_create", name="n", price=1.5),
            ("POST", "/items", '{"name": "n", "price": 1.5}'),
        )
        self.assertEqual(tools["shop_create"]["properties"]["price"]["exclusiveMinimum"], 0)
        self.assertEqual(self.echo(client, "shop_note")[:2], ("GET", "/own"))
        self.assertEqual(self.echo(client, "shop_log_in", name="Ada")[2], "name=Ada")

    def wait_for_tools(self, client, count):
        """The description of the service is only read when the server is running."""
        deadline = time.monotonic() + 5
        while len(client.list_tools()) != count and time.monotonic() < deadline:
            time.sleep(0.01)

    def test_openapi_from_a_file(self):
        """A path that begins with / belongs to the service, and everything else to the phone."""
        folder = self.tempdir()
        with open(os.path.join(folder, "api.json"), "w") as file:
            json.dump(DOCUMENT, file)
        with mock.patch.dict(os.environ, {"HOME": folder}):
            for path in ("~/api.json", f"file://{folder}/api.json"):
                client = self.plugged("shop", openapi=path)
                self.wait_for_tools(client, 5)
                self.assertIn("shop_create", self.names(client))
        app = self.app()
        app.connectors.plug("shop", {"url": self.url, "openapi": "~/no.json"})
        with self.assertRaisesRegex(ToolError, "no.json: No such file"):
            app.connectors.refresh("shop")

    def test_descriptions_that_cannot_be_used(self):
        for path, problem in (
            ("/broken.json", "is not JSON"),
            ("/state", "this is not an OpenAPI document"),
            ("/gone", "shop has no /gone"),
        ):
            with self.subTest(path):
                app = self.app()
                app.connectors.plug("shop", {"url": self.url, "openapi": path})
                with self.assertRaisesRegex(ToolError, problem):
                    app.connectors.refresh("shop")


class OpenApi(unittest.TestCase):
    def test_details(self):
        found = requests_in(DOCUMENT)
        self.assertEqual(
            {name: each["request"] for name, each in found.items()},
            {
                "read_item": "GET /items/{item_id}?q={q}",
                "delete_items_item_id": "DELETE /items/{item_id}",
                "create": "POST /items",
                "note": "POST /note",
                "log_in": "POST /login",
            },
        )
        read = found["read_item"]
        self.assertEqual(read["description"], "Read an item")
        self.assertEqual(
            read["arguments"]["q"],
            {"type": ["string", "null"], "description": "What to look for", "required": False},
        )
        self.assertEqual(read["headers"], {"x-key": "{x_key}"})
        create = found["create"]
        self.assertEqual(create["json"]["name"], "{name}")
        self.assertEqual(create["arguments"]["name"], {"type": "string", "required": True})
        self.assertEqual(create["arguments"]["size"]["enum"], ["s", "l", None])
        self.assertLess(len(json.dumps(create)), 10_000)  # although an item contains items
        self.assertEqual(found["note"]["text"], "{body}")
        self.assertEqual(found["log_in"]["form"], {"name": "{name}"})

    def test_two_with_the_same_name(self):
        paths = {f"/{name}": {"get": {"operationId": "same"}} for name in ("a", "b", "c")}
        self.assertEqual(
            list(requests_in({"openapi": "3.1.0", "paths": paths})), ["same", "same_2", "same_3"]
        )
        many = {f"/{number}": {"get": {}} for number in range(MAX_REQUESTS + 5)}
        self.assertEqual(len(requests_in({"openapi": "3.1.0", "paths": many})), MAX_REQUESTS)

    def test_other_documents(self):
        for document in ({}, [], {"openapi": "3.0.0"}, {"paths": {}, "swagger": "2.0"}):
            with self.subTest(document), self.assertRaises(ToolError):
                requests_in(document)


if __name__ == "__main__":
    sys.exit(unittest.main())
