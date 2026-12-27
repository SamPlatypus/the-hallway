"""``resources/...`` and ``completion/complete``, inside the server and in plugins."""

from __future__ import annotations

import base64
import os
import textwrap
import time
import unittest
from datetime import date
from enum import Enum
from typing import Annotated, Literal
from unittest import mock

from hallway import (
    Context,
    Embedded,
    Field,
    Hallway,
    Image,
    Link,
    NotFound,
    Resource,
    ToolError,
    resource,
    tool,
)
from hallway.errors import HallwayError, RpcError
from hallway.protocol import jsonrpc
from hallway.protocol.versions import LEGACY_VERSIONS, MODERN_VERSIONS
from hallway.registry import watch
from hallway.registry.completion import rank
from hallway.registry.registry import make_cursor
from hallway.resources import updates
from hallway.resources.resource import MAX_LISTED, FunctionResource
from hallway.testing import FakeContext, read

from .support import ServerCase, age, wait_until

NOTES = {"shopping": "milk", "übung 1": "x", "a/b": "slash"}


@resource("notes://today", fresh=2.5)
def today() -> str:
    """What is planned today.

    More details.
    """
    return "nothing"


@resource("notes://{name}{?upper}", index=lambda: list(NOTES))
def note(name: str, upper: bool = False) -> str | None:
    """One of my notes.

    Args:
        name: Which one
        upper: In capital letters
    """
    text = NOTES.get(name)
    return text.upper() if text and upper else text


class AppCase(ServerCase):
    def app(self, *things, start=True, **options):
        app = Hallway("test", calls_per_minute=0, **options)
        app.resources.add(*things)
        self.addCleanup(app.server.stop, grace=0.1)
        if start:
            app.start()
        return app

    def ask(self, app, **options):
        return self.client(app.server, **options)

    def assertRefuses(self, client, uri, code, *fragments):
        with self.assertRaises(RpcError) as caught:
            client.read_resource(uri)
        self.assertEqual(caught.exception.code, code, caught.exception)
        self.assertEqual(caught.exception.data["uri"], uri)
        for fragment in fragments:
            self.assertIn(fragment, caught.exception.message)


class Reading(AppCase):
    def test_every_protocol_version(self):
        app = self.app(today, note)
        for version in (*MODERN_VERSIONS, *LEGACY_VERSIONS):
            with self.subTest(version):
                client = self.ask(app, protocol=version)
                listed = client.list_resources()
                self.assertEqual(
                    listed[0],
                    {
                        "uri": "notes://today",
                        "name": "today",
                        "description": "What is planned today.\n\nMore details.",
                        "mimeType": "text/plain",
                    },
                )
                self.assertEqual(
                    [r["uri"] for r in listed[1:]],
                    ["notes://shopping", "notes://%C3%BCbung%201", "notes://a%2Fb"],
                )
                [template] = client.list_resource_templates()
                self.assertEqual(template["uriTemplate"], "notes://{name}{?upper}")
                self.assertEqual(template["name"], "note")
                self.assertEqual(
                    client.read_resource("notes://a%2Fb?upper=true"),
                    [
                        {
                            "uri": "notes://a%2Fb?upper=true",
                            "mimeType": "text/plain",
                            "text": "SLASH",
                        }
                    ],
                )
                modern = version in MODERN_VERSIONS
                code = jsonrpc.INVALID_PARAMS if modern else jsonrpc.LEGACY_RESOURCE_NOT_FOUND
                self.assertRefuses(client, "notes://none", code, "There is no notes://none")

    def test_a_way_to_write_an_address(self):
        client = self.ask(self.app(today, note))
        for uri in ("NOTES://today", " notes://today", "notes://%74oday"):
            with self.subTest(uri):
                [item] = client.read_resource(uri)
                self.assertEqual((item["uri"], item["text"]), (uri, "nothing"))
        [item] = client.read_resource("notes://übung 1")
        self.assertEqual(item["text"], "x")

    def test_wrong_addresses(self):
        client = self.ask(self.app(today, note))
        invalid = jsonrpc.INVALID_PARAMS
        self.assertRefuses(client, "note://today", invalid, "Did you mean notes://today?")
        self.assertRefuses(client, "notes://tody", invalid, "There is no notes://tody")
        self.assertRefuses(client, "other://x", invalid, "There is no other://x")
        self.assertRefuses(client, "notes://a?other=1", invalid, "There is no")
        self.assertRefuses(client, "notes://a?upper=maybe", invalid, "upper")
        self.assertRefuses(client, "notes://", invalid, "name")
        self.assertRefuses(client, "notes://" + "x" * 5000, invalid, "5008 characters")
        for value in ("..", "..%2Fsecret", "%2Fetc%2Fpasswd", "~root", "a%2F..%2F..%2Fb", "x%00y"):
            self.assertRefuses(client, f"notes://{value}", invalid, "must not lead out")
        for params in ({}, {"uri": 5}, {"uri": ""}):
            with self.assertRaises(RpcError) as caught:
                client.request("resources/read", params)
            self.assertEqual(caught.exception.code, invalid)

    def test_the_best_template_wins(self):
        def show(name):
            return lambda **values: f"{name} {values}"

        texts = ("x://{+rest}", "x://{a}/{b}", "x://notes/{b}", "x://notes/{b}.md")
        app = self.app()
        for text in texts:
            names = {"x://{+rest}": "rest", "x://{a}/{b}": "a, b"}.get(text, "b")
            scope = {}
            exec(f"def f({names}): return {text!r}", scope)
            app.resource(text)(scope["f"])
        app.resource("x://notes/fixed")(lambda: "fixed")
        client = self.ask(app)
        for uri, expected in {
            "x://1/2/3": texts[0],
            "x://1/2": texts[1],
            "x://notes/2": texts[2],
            "x://notes/2.md": texts[3],
            "x://notes/fixed": "fixed",
        }.items():
            with self.subTest(uri):
                self.assertEqual(client.read_resource(uri)[0]["text"], expected)

    def test_what_a_function_may_return(self):
        def one(kind: str) -> object:
            return {
                "text": "hello",
                "bytes": b"\x00\x01",
                "dict": {"a": [1, 2]},
                "image": Image(b"png", "image/png"),
                "several": ["a", b"b", Embedded("x://other", "c", "text/csv")],
                "empty": "",
                "none": None,
            }[kind]

        app = self.app()
        app.resource("x://{kind}")(one)
        client = self.ask(app)

        def got(kind):
            return [
                (item["uri"], item.get("mimeType"), item.get("text", item.get("blob")))
                for item in client.read_resource(f"x://{kind}")
            ]

        self.assertEqual(got("text"), [("x://text", "text/plain", "hello")])
        blob = base64.b64encode(b"\x00\x01").decode()
        self.assertEqual(got("bytes"), [("x://bytes", "application/octet-stream", blob)])
        self.assertEqual(got("dict"), [("x://dict", "application/json", '{"a": [1, 2]}')])
        self.assertEqual(got("image")[0][:2], ("x://image", "image/png"))
        self.assertEqual(got("empty"), [("x://empty", "text/plain", "")])
        self.assertEqual([item[0] for item in got("several")][2], "x://other")
        self.assertRefuses(client, "x://none", jsonrpc.INVALID_PARAMS, "There is no x://none")

    def test_errors(self):
        app = self.app()

        @app.resource("x://{kind}")
        def fail(kind: str) -> str:
            if kind == "missing":
                raise FileNotFoundError("/private/path")
            if kind == "absent":
                raise NotFound("The cupboard is bare")
            if kind == "tool":
                raise ToolError("Try again tomorrow")
            raise ZeroDivisionError("oops")

        client = self.ask(app)
        invalid, internal = jsonrpc.INVALID_PARAMS, jsonrpc.INTERNAL_ERROR
        self.assertRefuses(client, "x://missing", invalid, "There is no x://missing")
        self.assertRefuses(client, "x://absent", invalid, "The cupboard is bare")
        self.assertRefuses(client, "x://tool", internal, "Try again tomorrow")
        self.assertRefuses(client, "x://other", internal, "ZeroDivisionError")

    def test_caching(self):
        app = self.app(today, note)
        client = self.ask(app)
        found = client.request("resources/read", {"uri": "notes://today"})
        self.assertEqual((found["ttlMs"], found["cacheScope"]), (2500, "private"))
        found = client.request("resources/read", {"uri": "notes://shopping"})
        self.assertEqual(found["ttlMs"], 0)
        self.assertEqual(client.request("resources/list", {})["ttlMs"], 5000)
        self.assertGreater(client.request("resources/templates/list", {})["ttlMs"], 5000)
        old = self.ask(app, protocol="legacy").request("resources/read", {"uri": "notes://today"})
        self.assertEqual(list(old), ["contents"])

    def test_asking_the_user(self):
        app = self.app()

        @app.resource("x://secret", fresh=60)
        def secret(ctx: Context) -> str | None:
            return "42" if ctx.confirm("May I?") else None

        for protocol in ("modern", "legacy"):
            with self.subTest(protocol):
                answers = [{"action": "accept"}, {"action": "decline"}]
                client = self.ask(app, protocol=protocol, on_elicit=lambda _: answers.pop(0))
                found = client.request("resources/read", {"uri": "x://secret"})
                self.assertEqual(found["contents"][0]["text"], "42")
                if protocol == "modern":
                    self.assertEqual(found["ttlMs"], 0)  # an answer is nothing to keep
                with self.assertRaises(RpcError):
                    client.read_resource("x://secret")
        with self.assertRaises(RpcError) as caught:
            self.ask(app).read_resource("x://secret")
        self.assertEqual(caught.exception.code, jsonrpc.MISSING_CLIENT_CAPABILITY)

    def test_a_time_limit(self):
        app = self.app()
        app.resource("x://slow", timeout=0.1)(lambda: time.sleep(1))
        client = self.ask(app)
        self.assertRefuses(client, "x://slow", jsonrpc.INTERNAL_ERROR, "took longer than")


class Writing(AppCase):
    """How resources are written."""

    def test_a_class(self):
        class DayPlan(Resource):
            """The plan for a day."""

            uri = "plan://{day}{?short}"
            audience = "user"
            priority = 0.5
            title = "Plan"

            def read(self, day: date, short: bool = False) -> str:
                return f"{day:%d.%m.%Y} {short}"

            def index(self) -> list[Link]:
                return [Link("plan://2026-12-24", "Christmas Eve", size=5)]

        app = self.app(DayPlan)
        client = self.ask(app)
        self.assertEqual(
            client.list_resource_templates(),
            [
                {
                    "uriTemplate": "plan://{day}{?short}",
                    "name": "day_plan",
                    "title": "Plan",
                    "description": "The plan for a day.",
                    "mimeType": "text/plain",
                    "annotations": {"audience": ["user"], "priority": 0.5},
                }
            ],
        )
        [listed] = client.list_resources()
        self.assertEqual(listed["name"], "Christmas Eve")
        self.assertEqual(listed["size"], 5)
        self.assertEqual(client.read_resource(listed["uri"])[0]["text"], "24.12.2026 False")
        self.assertRefuses(client, "plan://2026-02-30", jsonrpc.INVALID_PARAMS, "2026-02-30")

    def test_mistakes_are_reported_at_once(self):
        def one(name: str) -> str:
            return name

        cases = {
            "x://fixed": (one, "it has no variables"),
            "x://{other}": (one, "write {name} into the address"),
            "x://{name}/{more}": (one, "no parameter for {more}"),
            "x://a{?name}": (one, "needs a default"),
            "x://{name}{name}": (one, "appears twice"),
            "x://{name": (one, "is not possible here"),
            "": (one, "needs an address"),
            "no scheme": (lambda: "", "uri"),
        }
        app = self.app()
        for uri, (function, message) in cases.items():
            errors = (TypeError, HallwayError)
            with self.subTest(uri), self.assertRaisesRegex(errors, message.replace("{", r"\{")):
                app.resources.add(FunctionResource(uri, function))
        with self.assertRaisesRegex(TypeError, "no option 'mimetype'"):
            resource("x://a", mimetype="text/plain")(lambda: "")
        with self.assertRaisesRegex(TypeError, "needs an address"):
            resource(one)
        with self.assertRaisesRegex(TypeError, "choices for 'nme'"):
            app.resource("x://{name}", choices={"nme": []})(one)
        self.assertEqual(self.ask(app).list_resources(), [])

    def test_the_testing_helper(self):
        self.assertEqual(read(note, "notes://a%2Fb").text, "slash")
        self.assertEqual(read(note, "NOTES://shopping?upper=1").text, "MILK")
        with self.assertRaises(NotFound):
            read(note, "notes://none")
        with self.assertRaises(NotFound):
            read(note, "other://none")
        with self.assertRaises(RpcError):
            read(note, "notes://..")

        @resource("x://{number}", mime_type="application/x-thing")
        def thing(number: int, ctx: Context) -> bytes:
            ctx.updated(f"x://{number + 1}")
            return bytes(number)

        ctx = FakeContext()
        found = read(thing, "x://3", ctx=ctx)
        self.assertEqual((found.data, found.mime_type), (b"\0\0\0", "application/x-thing"))
        self.assertEqual(ctx.updates, ["x://4"])

    def test_adding_and_removing_while_running(self):
        app = self.app(today)
        client = self.ask(app)
        with client.listen(resources=True) as changes:
            app.resources.add(note)
            self.assertEqual(changes.get(5)[0], "notifications/resources/list_changed")
            self.assertEqual(client.read_resource("notes://shopping")[0]["text"], "milk")
            self.assertTrue(app.resources.remove("notes://{name}{?upper}"))
            self.assertEqual(changes.get(5)[0], "notifications/resources/list_changed")
        self.assertEqual(len(client.list_resources()), 1)
        self.assertFalse(app.resources.remove("notes://{name}{?upper}"))


class Listing(AppCase):
    def test_pages(self):
        app = self.app()
        for number in range(130):
            app.resources.add(FunctionResource(f"a://{number:03}", lambda: ""))
        app.resource("b://{n}", index=lambda: range(250))(lambda n: n)
        app.resource("c://{n}", index=lambda: ["last"])(lambda n: n)
        client = self.ask(app)
        pages = []
        params = {}
        while True:
            page = client.request("resources/list", params)
            pages.append([item["uri"] for item in page["resources"]])
            if "nextCursor" not in page:
                break
            params = {"cursor": page["nextCursor"]}
        found = [uri for page in pages for uri in page]
        self.assertEqual(len(found), len(set(found)))
        self.assertEqual(found, client_uris := [r["uri"] for r in client.list_resources()])
        self.assertIn("a://129", client_uris)
        self.assertIn("b://249", client_uris)
        self.assertEqual(client_uris[-1], "c://last")
        forged = [
            make_cursor(*parts)
            for parts in (
                ("tool", "x"),
                ("index", ""),
                ("index", "{}"),
                ("index", "[1, 2]"),
                ("index", '["a"]'),
                ("index", '["a", {}]'),
                ("index", '["", "x", "y"]'),
                ("index", "[" * 100_000),
            )
        ]
        for cursor in ("nonsense", 5, *forged):
            with self.subTest(str(cursor)[:20]), self.assertRaises(RpcError) as caught:
                client.request("resources/list", {"cursor": cursor})
            self.assertEqual(caught.exception.code, jsonrpc.INVALID_PARAMS)

    def test_a_long_index_is_cut(self):
        app = self.app()
        app.resource("b://{n}", index=lambda: iter(range(10**9)))(lambda n: n)
        self.assertEqual(len(self.ask(app).list_resources()), MAX_LISTED)

    def test_one_bad_index_does_not_spoil_the_list(self):
        def broken():
            raise OSError("no")

        app = self.app(today)
        app.resource("a://{n}", index=broken)(lambda n: n)
        app.resource("b://{n}", index=lambda: [Link("not an address", "x"), "good"])(lambda n: n)
        listed = [item["uri"] for item in self.ask(app).list_resources()]
        self.assertEqual(listed, ["notes://today", "b://good"])
        self.assertLogged("cannot list a://{n}")
        self.assertLogged("lists something wrong")

    def test_an_index_of_dicts(self):
        app = self.app()
        app.resource(
            "x://{kind}/{n}",
            index=lambda ctx: [{"kind": "a", "n": 1}, {"kind": ctx.client, "n": 2}],
        )(lambda kind, n: n)
        listed = self.ask(app).list_resources()
        self.assertEqual(listed[0], {"uri": "x://a/1", "name": "a/1"})
        self.assertEqual(len(listed), 2)


class Color(Enum):
    RED = "red"
    GREEN = "green"


class Completing(AppCase):
    def complete(self, client, uri, name, value, **known):
        return client.complete({"type": "ref/resource", "uri": uri}, name, value, known)

    def test_where_suggestions_come_from(self):
        def cities(value: str) -> list[str]:
            return [f"{value}burg"]

        def streets(city: str) -> list[str]:
            return [f"{city} street", "other road"]

        uri = "x://{color}/{size}/{city}/{street}{?wide,number}"
        app = self.app(note)

        @app.resource(uri, choices={"city": cities, "street": streets, "number": (1, 2, 12)})
        def place(
            color: Color,
            size: Literal["small", "large"],
            city: str,
            street: str,
            wide: bool = False,
            number: int = 1,
        ) -> str:
            return ""

        client = self.ask(app)
        self.assertEqual(self.complete(client, uri, "color", ""), ["red", "green"])
        self.assertEqual(self.complete(client, uri, "size", "La"), ["large"])
        self.assertEqual(self.complete(client, uri, "city", "Ham"), ["Hamburg"])
        self.assertEqual(self.complete(client, uri, "street", "st"), [])
        self.assertEqual(self.complete(client, uri, "street", "st", city="A"), ["A street"])
        self.assertEqual(self.complete(client, uri, "wide", "t"), ["true"])
        self.assertEqual(self.complete(client, uri, "number", "2"), ["2", "12"])
        # Without choices, the index helps.
        template = "notes://{name}{?upper}"
        self.assertEqual(self.complete(client, template, "name", "ubu"), ["übung 1"])
        self.assertEqual(self.complete(client, template, "upper", ""), ["true", "false"])

    def test_an_index_with_several_variables(self):
        places = [{"a": "x", "b": 1}, {"a": "x", "b": 2}, {"a": "y", "b": 3}]
        app = self.app()
        app.resource("p://{a}/{b}", index=lambda: places)(lambda a, b: "")
        client = self.ask(app)
        self.assertEqual(self.complete(client, "p://{a}/{b}", "a", ""), ["x", "y"])
        self.assertEqual(self.complete(client, "p://{a}/{b}", "b", "", a="x"), ["1", "2"])

    def test_mistakes(self):
        app = self.app(today, note)
        app.resource("x://{a}", choices={"a": lambda: 1 / 0})(lambda a: a)
        client = self.ask(app)
        with self.assertRaisesRegex(RpcError, "ZeroDivisionError") as caught:
            self.complete(client, "x://{a}", "a", "b" * 5000)
        self.assertEqual(caught.exception.code, jsonrpc.INTERNAL_ERROR)
        good = {"type": "ref/resource", "uri": "notes://{name}{?upper}"}
        argument = {"name": "name", "value": ""}
        for params in (
            {"argument": argument},
            {"ref": good},
            {"ref": good, "argument": {"name": "other", "value": ""}},
            {"ref": good, "argument": {"name": "name"}},
            {"ref": {"type": "ref/resource", "uri": "x://none"}, "argument": argument},
            {"ref": {"type": "ref/other"}, "argument": argument},
            {"ref": {"type": "ref/prompt", "name": "none"}, "argument": argument},
        ):
            with self.subTest(params), self.assertRaises(RpcError) as caught:
                client.request("completion/complete", params)
            self.assertEqual(caught.exception.code, jsonrpc.INVALID_PARAMS)
        fixed = {"type": "ref/resource", "uri": "notes://today"}
        found = client.request("completion/complete", {"ref": fixed, "argument": argument})
        self.assertEqual(found["completion"], {"values": [], "total": 0, "hasMore": False})

    def test_limits(self):
        app = self.app()
        app.resource("x://{a}", choices={"a": range(500)})(lambda a: a)
        client = self.ask(app)
        ref = {"type": "ref/resource", "uri": "x://{a}"}
        params = {"ref": ref, "argument": {"name": "a", "value": ""}}
        found = client.request("completion/complete", params)["completion"]
        self.assertEqual((len(found["values"]), found["total"], found["hasMore"]), (100, 500, True))
        with self.assertRaises(RpcError) as caught:
            for _ in range(700):
                client.request("completion/complete", params)
        self.assertEqual(caught.exception.data["reason"], "busy")

    def test_ranking(self):
        values = ["old notes", "Notes", "banknotes", "nooteas", "other", "NÖTES new"]
        best = ["Notes", "NÖTES new", "old notes", "banknotes", "nooteas"]
        self.assertEqual(rank(values, "notes"), best)
        self.assertEqual(rank(values, " "), values)


class Updates(AppCase):
    """Telling clients that a resource has changed."""

    def watched_app(self):
        self.folder = self.tempdir()
        self.path = os.path.join(self.folder, "a.txt")
        self.write("one")
        age(self.folder)
        app = self.app()

        @app.resource(
            "n://{name}",
            watch=os.path.join(self.folder, "{name}.txt"),
            index=lambda: [name[:-4] for name in os.listdir(self.folder)],
        )
        def note(name: str) -> str:
            with open(os.path.join(self.folder, f"{name}.txt"), encoding="utf-8") as file:
                return file.read()

        return app

    def write(self, text, name="a.txt"):
        with open(os.path.join(self.folder, name), "w", encoding="utf-8") as file:
            file.write(text)

    def test_a_change_before_the_first_look(self):
        """A client can be told that it hears about changes, before anybody has looked."""
        updated, listed = "notifications/resources/updated", "notifications/resources/list_changed"
        for change, expected in (
            (lambda: self.write("two"), [updated]),
            (lambda: os.unlink(self.path), [updated, listed]),
            (lambda: self.write("new", "b.txt"), [listed]),
            (lambda: None, []),
        ):
            app = self.watched_app()
            noticing = app.resources._updates
            follow = noticing._follow

            def late(change=change, follow=follow):
                change()
                follow()

            with (
                self.subTest(expected),
                mock.patch.object(noticing, "_follow", late),
                self.ask(app).listen(uris=["n://a"], resources=True) as changes,
            ):
                wait_until(lambda noticing=noticing: noticing._watcher is not None)
                found = [changes.get(5)[0] for _ in expected]
                self.assertEqual(sorted(found, reverse=True), expected)
                self.assertIsNone(changes.get(0.2))
            app.stop()

    def test_how_exact_the_times_of_files_are(self):
        app = self.watched_app()
        client = self.ask(app)
        now = time.time()
        os.utime(self.path, (now - 1, now - 1))
        for shared, expected in ((False, None), (True, "n://a")):
            with (
                self.subTest(shared),
                mock.patch.object(updates, "is_shared", lambda _, shared=shared: shared),
                client.listen(uris=["n://a"]) as changes,
            ):
                found = changes.get(5 if expected else 0.2)
                self.assertEqual(found and found[1]["uri"], expected)
            wait_until(lambda: not app.resources._updates._known)

    def test_a_file_changes(self):
        app = self.watched_app()
        client = self.ask(app)
        with client.listen(uris=["n://a", "n://later", "x://unknown"]) as changes:
            self.assertEqual(changes.honored["resourceSubscriptions"], ["n://a", "n://later"])
            wait_until(lambda: app.resources._updates._watcher is not None)
            self.write("two, longer")
            method, params = changes.get(5)
            self.assertEqual(method, "notifications/resources/updated")
            self.assertEqual(params["uri"], "n://a")
            self.write("new", "later.txt")
            self.assertEqual(changes.get(5)[1]["uri"], "n://later")
            self.write("other", "unrelated.txt")
            os.unlink(self.path)
            self.assertEqual(changes.get(5)[1]["uri"], "n://a")
        wait_until(lambda: app.resources._updates._watcher is None, what="the end of watching")
        self.assertNothingLoggedAbove()

    def test_older_clients(self):
        app = self.watched_app()
        changes = []
        client = self.ask(app, protocol="legacy", on_change=lambda *change: changes.append(change))
        self.assertEqual(client.request("resources/subscribe", {"uri": "n://a"}), {})
        wait_until(lambda: app.resources._updates._watcher is not None)
        self.write("two, longer")
        wait_until(lambda: changes)
        self.assertEqual(changes, [("notifications/resources/updated", {"uri": "n://a"})])
        client.request("resources/unsubscribe", {"uri": "n://a"})
        wait_until(lambda: app.resources._updates._watcher is None)
        with self.assertRaises(RpcError) as caught:
            client.request("resources/subscribe", {"uri": "x://unknown"})
        self.assertEqual(caught.exception.code, jsonrpc.LEGACY_RESOURCE_NOT_FOUND)
        with self.assertRaises(RpcError) as caught:
            self.ask(app).request("resources/subscribe", {"uri": "n://a"})
        self.assertEqual(caught.exception.code, jsonrpc.METHOD_NOT_FOUND)

    def test_the_list_changes(self):
        app = self.watched_app()
        client = self.ask(app)
        with client.listen(resources=True) as changes:
            wait_until(lambda: app.resources._updates._watcher is not None)
            self.write("y", "new.txt")
            self.assertEqual(changes.get(5)[0], "notifications/resources/list_changed")
            self.write("only the content", "new.txt")
            time.sleep(0.4)
            self.assertIsNone(changes.get(0))
            os.makedirs(os.path.join(self.folder, "below"))
            self.assertEqual(changes.get(5)[0], "notifications/resources/list_changed")
            # Folders that appear later are watched as well.
            wait_until(lambda: len(app.resources._updates._folders) == 2)
            self.write("z", "below/newer.txt")
            self.assertEqual(changes.get(5)[0], "notifications/resources/list_changed")
        wait_until(lambda: app.resources._updates._watcher is None)

    def test_the_list_for_older_clients(self):
        """They hear about changed lists without asking, but only if they use this one."""
        app = self.watched_app()
        changes = []
        client = self.ask(app, protocol="legacy", on_change=lambda *change: changes.append(change))
        client.list_tools()
        self.write("x", "before.txt")
        time.sleep(0.3)
        self.assertIsNone(app.resources._updates._watcher)
        self.assertEqual(changes, [])
        self.assertEqual(len(client.list_resources()), 2)
        wait_until(lambda: app.resources._updates._watcher is not None)
        self.write("y", "after.txt")
        wait_until(lambda: changes)
        self.assertEqual(changes, [("notifications/resources/list_changed", {})])
        client.close()
        wait_until(lambda: app.resources._updates._watcher is None)

    def test_nothing_is_lost_in_between(self):
        app = self.watched_app()
        noticing = app.resources._updates
        client = self.ask(app)
        with (
            mock.patch.object(updates.Updates, "_check"),
            client.listen(uris=["n://a"], resources=True) as changes,
        ):
            wait_until(lambda: "n://a" in noticing._known and noticing._trees)
            self.write("two, longer")
            self.write("two", "b.txt")
            with client.listen(uris=["n://b"]):  # looks at everything again
                wait_until(lambda: "n://b" in noticing._known)
                mock.patch.stopall()
                self.assertIsNone(changes.get(0.2))
        age(self.folder)
        with client.listen(uris=["n://a"], resources=True) as changes:
            wait_until(lambda: "n://a" in noticing._known and noticing._trees)
            with mock.patch.object(noticing, "_something_changed"):
                self.write("three, even longer")
                self.write("three", "c.txt")
                noticing._follow()
            noticing._check()
            found = {changes.get(5)[0], changes.get(5)[0]}
        self.assertEqual(
            found, {"notifications/resources/updated", "notifications/resources/list_changed"}
        )

    def test_stopping_and_starting_again(self):
        app = self.watched_app()
        for _ in range(2):
            client = self.ask(app)
            changes = client.listen(uris=["n://a"])
            wait_until(lambda: app.resources._updates._watcher is not None)
            self.write("two, longer" + os.urandom(3).hex() * _)
            self.assertEqual(changes.get(5)[1]["uri"], "n://a")
            app.resources._updates._is_waiting = True  # a check was about to begin
            app.stop()
            self.assertIsNone(app.resources._updates._watcher)
            app.start()

    def test_where_the_kernel_reports_nothing(self):
        """Such as changes by other apps in the shared storage of a phone."""
        app = self.watched_app()
        client = self.ask(app)
        folder = os.path.realpath(self.folder)
        with (
            mock.patch.object(watch, "_EVENTS", 0x400),
            mock.patch.object(updates, "is_shared", lambda path: path.startswith(folder)),
            mock.patch.object(updates, "_LOOK_SECONDS", 0.05),
            client.listen(uris=["n://a"]) as changes,
        ):
            wait_until(lambda: app.resources._updates._timer is not None)
            self.write("two, longer")
            self.assertEqual(changes.get(5)[1]["uri"], "n://a")
            self.write("three, even longer")
            self.assertEqual(changes.get(5)[1]["uri"], "n://a")

    def test_without_the_kernel(self):
        app = self.watched_app()
        client = self.ask(app)
        with (
            mock.patch.object(watch.Watcher, "_open", return_value=-1),
            mock.patch.object(watch, "POLL_SECONDS", 0.05),
            client.listen(uris=["n://a"]) as changes,
        ):
            wait_until(lambda: app.resources._updates._watcher is not None)
            self.write("two, longer")
            self.assertEqual(changes.get(5)[1]["uri"], "n://a")

    def test_a_function_says_so(self):
        app = self.app(today, note)

        @app.tool
        def change(uri: str, ctx: Context) -> str:
            ctx.updated(uri)
            return "done"

        client = self.ask(app)
        with client.listen(uris=["NOTES://today", "notes://a"]) as changes:
            client.call_tool("change", {"uri": "notes://other"})
            client.call_tool("change", {"uri": "notes://today"})
            # The client gets the address the way it has written it.
            self.assertEqual(changes.get(5)[1]["uri"], "NOTES://today")
            client.call_tool("change", {"uri": "notes://a/b"})
            self.assertEqual(changes.get(5)[1]["uri"], "notes://a/b")
            app.resources.updated("notes://a")
            self.assertEqual(changes.get(5)[1]["uri"], "notes://a")
            self.assertIsNone(changes.get(0))


PLUGIN = '''
"""A plugin with resources."""
import os
from hallway import Context, NotFound, resource, tool

def names(ctx: Context):
    return sorted(name[:-4] for name in os.listdir(ctx.data_dir) if name.endswith(".txt"))

@resource("memo://{name}", index=names, watch="{name}.txt")
def memo(name: str, ctx: Context) -> str:
    """A memo."""
    if name == "crash":
        os._exit(3)
    if name == "bare":
        raise NotFound("Nothing here")
    with open(os.path.join(ctx.data_dir, name + ".txt")) as file:
        return file.read()

@resource("memo://pid/number", fresh=1)
def pid() -> int:
    return os.getpid()

@tool
def save(name: str, text: str, ctx: Context) -> str:
    with open(os.path.join(ctx.data_dir, name + ".txt"), "w") as file:
        file.write(text)
    ctx.updated("memo://all")
    return "saved"
'''


class Plugins(AppCase):
    """Resources of plugins, which run in a process of their own."""

    def plugin_app(self, source=PLUGIN):
        home = self.tempdir()
        os.makedirs(os.path.join(home, "plugins"))
        with open(os.path.join(home, "plugins", "memos.py"), "w", encoding="utf-8") as file:
            file.write(textwrap.dedent(source))
        self.home = home
        return self.app(home=home)

    def test_reading_and_listing(self):
        app = self.plugin_app()
        client = self.ask(app)
        client.call_tool("save", {"name": "b", "text": "bee"})
        client.call_tool("save", {"name": "a b", "text": "ay"})
        self.assertEqual(
            [item["uri"] for item in client.list_resources()],
            ["memo://pid/number", "memo://a%20b", "memo://b"],
        )
        self.assertEqual(client.read_resource("memo://a%20b")[0]["text"], "ay")
        number = client.read_resource("memo://pid/number")[0]
        self.assertNotEqual(int(number["text"]), os.getpid())
        self.assertEqual(
            client.complete({"type": "ref/resource", "uri": "memo://{name}"}, "name", "a"), ["a b"]
        )
        invalid, internal = jsonrpc.INVALID_PARAMS, jsonrpc.INTERNAL_ERROR
        self.assertRefuses(client, "memo://none", invalid, "There is no memo://none")
        self.assertRefuses(client, "memo://bare", invalid, "Nothing here")
        self.assertRefuses(client, "memo://..%2Fx", invalid, "must not lead out")
        self.assertRefuses(client, "memo://crash", internal)
        self.assertEqual(client.read_resource("memo://b")[0]["text"], "bee")

    def test_updates(self):
        app = self.plugin_app()
        client = self.ask(app)
        with client.listen(uris=["memo://b", "memo://all"]) as changes:
            wait_until(lambda: app.resources._updates._watcher is not None)
            client.call_tool("save", {"name": "b", "text": "bee"})
            found = {changes.get(5)[1]["uri"], changes.get(5)[1]["uri"]}
        self.assertEqual(found, {"memo://b", "memo://all"})

    def test_a_plugin_changes_its_resources(self):
        app = self.plugin_app()
        client = self.ask(app)
        self.assertEqual(len(client.list_resource_templates()), 1)
        with client.listen(resources=True) as changes:
            path = os.path.join(self.home, "plugins", "memos.py")
            with open(path, "a", encoding="utf-8") as file:
                file.write('\n@resource("memo://new")\ndef new() -> str: return "new"\n')
            self.assertEqual(changes.get(10)[0], "notifications/resources/list_changed")
        self.assertEqual(client.read_resource("memo://new")[0]["text"], "new")

    def test_mistakes_in_a_plugin(self):
        app = self.plugin_app(
            """
            from hallway import resource

            @resource("x://{a}")
            def wrong(b: str) -> str:
                return b
            """
        )
        self.assertEqual(self.ask(app).list_resource_templates(), [])
        self.assertLogged("does not appear in x://{a}")


class Bridge(AppCase):
    """Reading resources with tools."""

    def call(self, client, name, **arguments):
        result = client.call_tool(name, arguments)
        text = "\n".join(block.get("text", block["type"]) for block in result["content"])
        return ("error: " if result.get("isError") else "") + text

    def tools(self, client):
        return {found["name"]: found for found in client.list_tools()}

    def test_only_if_there_is_something(self):
        app = self.app()
        client = self.ask(app)
        self.assertEqual(self.tools(client), {})
        with client.listen(tools=True) as changes:
            app.resources.add(today)
            self.assertEqual(changes.get(5)[0], "notifications/tools/list_changed")
        [found] = self.tools(client).values()
        self.assertIn("notes://today - What is planned today.", found["description"])
        self.assertEqual(found["inputSchema"]["properties"]["uri"]["enum"], ["notes://today"])
        app.resources.add(note)
        self.assertEqual(set(self.tools(client)), {"read_resource", "list_resources"})
        app.resources.remove("notes://today")
        app.resources.remove("notes://{name}{?upper}")
        self.assertEqual(self.tools(client), {})

    def test_reading(self):
        app = self.app(today, note)
        app.resource("x://pic")(lambda: Image(b"png", "image/png"))
        app.resource("x://data")(lambda: b"\0")
        client = self.ask(app)
        self.assertEqual(self.call(client, "read_resource", uri="notes://today"), "nothing")
        self.assertEqual(self.call(client, "read_resource", uri=" notes://shopping "), "milk")
        self.assertEqual(self.call(client, "read_resource", uri="x://pic"), "image")
        self.assertEqual(self.call(client, "read_resource", uri="x://data"), "resource")
        self.assertIn(
            "Did you mean notes://shopping",
            self.call(client, "read_resource", uri="notes://shoping"),
        )
        self.assertIn("Put a value", self.call(client, "read_resource", uri="notes://{name}"))
        self.assertIn("error", self.call(client, "read_resource", uri="notes://.."))

    def test_listing(self):
        app = self.app(today, note)
        app.resource("x://{thing}")(lambda thing: thing)
        client = self.ask(app)
        self.assertEqual(
            self.call(client, "list_resources").split("\n"),
            [
                "notes://today - What is planned today.",
                "notes://shopping",
                "notes://%C3%BCbung%201 - übung 1",
                "notes://a%2Fb - a/b",
                "x://{thing}",
            ],
        )
        self.assertEqual(self.call(client, "list_resources", search="UBUNG").count("\n"), 0)
        # What another tool can read would only be in the way.
        app.share.phone()
        app.share.folder(self.tempdir(), "a")
        self.assertEqual(self.call(client, "list_resources").count("\n"), 4)
        self.assertIn("Nothing found", self.call(client, "list_resources", search="zzz"))

    def test_many(self):
        app = self.app()
        for number in range(60):
            app.resource(f"x://{number}", description="Something with a name")(lambda: "")
        client = self.ask(app)
        found = self.tools(client)
        self.assertLess(len(found["read_resource"]["description"]), 1100)
        self.assertIn("list_resources shows more", found["read_resource"]["description"])
        self.assertNotIn("enum", found["read_resource"]["inputSchema"]["properties"]["uri"])
        self.assertIn("[20 more.", self.call(client, "list_resources"))

    def test_without(self):
        app = self.app(today, resource_tools=False)
        self.assertEqual(self.tools(self.ask(app)), {})


class Conversions(unittest.TestCase):
    def test_field_details(self):
        @resource("x://{n}")
        def small(n: Annotated[int, Field(minimum=1, maximum=3)]) -> int:
            return n

        self.assertEqual(read(small, "x://3").text, "3")
        with self.assertRaisesRegex(RpcError, "n: "):
            read(small, "x://4")

    def test_a_function_stays_a_function(self):
        self.assertEqual(today(), "nothing")

        @tool
        @resource("x://{n}")
        def both(n: str) -> str:
            """Both a tool and a resource."""
            return n

        self.assertEqual(read(both, "x://3").text, "3")
        self.assertEqual(both("a"), "a")


if __name__ == "__main__":
    unittest.main()
