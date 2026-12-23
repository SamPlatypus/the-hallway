"""Describing tools: docstrings, type hints, results, modules."""

from __future__ import annotations

import collections
import dataclasses
import datetime
import decimal
import enum
import json
import os
import pathlib
import sqlite3
import sys
import types
import typing
import unittest
import uuid
from typing import Annotated, Any, Literal, NamedTuple, NewType, TypedDict

from hallway.errors import ToolError
from hallway.kit import content, docstring, hints, item, loader
from hallway.kit.context import Context
from hallway.kit.failure import duration, explain, trace
from hallway.kit.hints import Field, HintError
from hallway.registry import definitions
from hallway.registry.schema import Schema
from hallway.testing import FakeContext
from hallway.tools.tool import FunctionTool, Tool, tool

from .support import ServerCase


def check(function, descriptions=None):
    """The schema and a function that validates and converts arguments."""
    found = hints.parameters(function, descriptions or {})
    schema = Schema(found.schema)

    def convert(**arguments):
        problems = schema.problems(json.loads(json.dumps(arguments)))
        if problems:
            raise ValueError("; ".join(str(problem) for problem in problems))
        return found.convert(arguments)

    return found.schema, convert


class Docstrings(unittest.TestCase):
    def test_google_style(self):
        text, parameters = docstring.parse(
            """Finds notes.

            Looks at the title
            and the text.

            Args:
                word: What to look for. May be
                    a part of a word.
                limit (int, optional): How many.
                **options: More.

            Returns:
                A list of notes: the best first.

            Raises:
                KeyError: never
            """
        )
        self.assertEqual(text, "Finds notes.\n\nLooks at the title and the text.")
        self.assertEqual(
            parameters,
            {
                "word": "What to look for. May be a part of a word.",
                "limit": "How many.",
                "options": "More.",
            },
        )

    def test_sphinx_style(self):
        text, parameters = docstring.parse(
            """Finds notes.

            :param word: What to look for,
                as a text.
            :param int limit: How many.
            :type word: str
            :returns: A list.
            """
        )
        self.assertEqual(text, "Finds notes.")
        self.assertEqual(parameters, {"word": "What to look for, as a text.", "limit": "How many."})

    def test_what_is_kept(self):
        for source, expected in (
            (None, ""),
            ("", ""),
            ("  One line.  ", "One line."),
            ("Notes", "Notes"),  # the whole description, not a heading
            ("Notes:\n    Nothing to see.", ""),
            ("Does:\n- one\n- two\n  more\n1. three", "Does:\n- one\n- two\n  more\n1. three"),
            ("A.\n\n    code()\n\nB.", "A.\n\n    code()\n\nB."),
            ("Warns: loudly", "Warns: loudly"),
        ):
            with self.subTest(source):
                self.assertEqual(docstring.parse(source)[0], expected)


class Level(enum.Enum):
    LOW = 1
    HIGH = 2


class Color(str, enum.Enum):
    RED = "red"
    BLUE = "blue"


class Shape(enum.Enum):
    ROUND = b"o"
    SQUARE = b"x"


class Address(TypedDict):
    street: str
    number: typing.NotRequired[int] if sys.version_info >= (3, 11) else int


class Loose(TypedDict, total=False):
    word: str
    when: datetime.date


@dataclasses.dataclass
class Point:
    x: float
    y: float = 0.5
    tags: list[str] = dataclasses.field(default_factory=list)


@dataclasses.dataclass
class Node:
    name: str
    children: list[Node] = dataclasses.field(default_factory=list)


Id = NewType("Id", int)
Kind = typing.TypeVar("Kind", bound=str)


class Hints(unittest.TestCase):
    """Whatever the schema accepts, the function can use."""

    def one(self, hint, value, expected, schema=None):
        def function(value):
            pass

        function.__annotations__ = {"value": hint}
        found, convert = check(function)
        if schema is not None:
            self.assertEqual(found["properties"]["value"], schema)
        result = convert(value=value)["value"]
        self.assertEqual(result, expected)
        self.assertIs(type(result), type(expected))

    def refuse(self, hint, value):
        def function(value):
            pass

        function.__annotations__ = {"value": hint}
        with self.assertRaises(ValueError):
            check(function)[1](value=value)

    def test_simple_types(self):
        self.one(str, "a", "a", {"type": "string"})
        self.one(int, 5, 5, {"type": "integer"})
        self.one(int, 5.0, 5)  # the same number in JSON, but range() differs
        self.one(float, 5, 5.0, {"type": "number"})
        self.one(bool, True, True, {"type": "boolean"})
        self.one(None, None, None, {"type": "null"})
        self.one(Any, [1], [1], {})
        self.one(object, 1, 1, {})
        self.one(bytes, "aGk=", b"hi", {"type": "string", "contentEncoding": "base64"})
        self.one(Id, 7.0, 7, {"type": "integer"})
        self.one(Kind, "a", "a", {"type": "string"})
        self.refuse(int, "5")
        self.refuse(int, True)
        self.refuse(int, 5.5)
        self.refuse(str, 5)

    def test_times_and_paths(self):
        self.one(datetime.date, "2026-02-28", datetime.date(2026, 2, 28))
        self.refuse(datetime.date, "2026-02-30")
        self.one(datetime.datetime, "2026-02-28T10:30", datetime.datetime(2026, 2, 28, 10, 30))
        self.one(
            datetime.datetime,
            "2026-02-28 10:30:15Z",
            datetime.datetime(2026, 2, 28, 10, 30, 15, tzinfo=datetime.timezone.utc),
        )
        self.refuse(datetime.datetime, "tomorrow")
        self.one(datetime.time, "10:30", datetime.time(10, 30))
        self.one(uuid.UUID, str(uuid.UUID(int=5)), uuid.UUID(int=5))
        home = pathlib.Path(os.path.expanduser("~"))
        self.one(pathlib.Path, "~/a.txt", home / "a.txt", {"type": "string"})

    def test_collections(self):
        self.one(list[int], [1, 2.0], [1, 2], {"type": "array", "items": {"type": "integer"}})
        self.one(list, [1, "a"], [1, "a"], {"type": "array"})
        self.one(set[str], ["a", "b"], {"a", "b"})
        self.refuse(set[str], ["a", "a"])
        self.one(tuple[int, str], [1, "a"], (1, "a"))
        self.refuse(tuple[int, str], [1])
        self.refuse(tuple[int, str], [1, "a", 2])
        self.one(tuple[int, ...], [1, 2, 3], (1, 2, 3))
        self.one(tuple, [1], (1,))
        self.one(dict, {"a": 1}, {"a": 1}, {"type": "object"})
        self.one(dict[str, datetime.date], {"a": "2026-01-01"}, {"a": datetime.date(2026, 1, 1)})
        self.one(collections.abc.Sequence[int], [1.0], [1])
        self.one(collections.abc.Mapping[str, int], {"a": 1.0}, {"a": 1})

    def test_choices(self):
        self.one(Literal["a", "b"], "a", "a", {"type": "string", "enum": ["a", "b"]})
        self.one(Literal[1, "b"], 1, 1, {"enum": [1, "b"]})
        self.one(Color, "red", Color.RED, {"type": "string", "enum": ["red", "blue"]})
        self.one(Level, 2, Level.HIGH, {"enum": [1, 2]})
        self.one(Shape, "ROUND", Shape.ROUND)
        self.refuse(Color, "green")

    def test_unions(self):
        self.one(int | str, "a", "a", {"type": ["integer", "string"]})
        self.one(typing.Optional[int], None, None, {"type": ["integer", "null"]})  # noqa: UP045
        self.one(int | None, 5.0, 5)
        self.one(list[int] | int, 5.0, 5)
        self.one(list[int] | int, [5.0], [5])
        self.one(datetime.date | int, "2026-01-01", datetime.date(2026, 1, 1))
        self.one(datetime.date | str, "today", "today")
        self.one(datetime.date | str, "2026-01-01", datetime.date(2026, 1, 1))
        self.one(Point | None, {"x": 1}, Point(1.0))
        self.one(Literal["a"] | None, None, None, {"enum": ["a", None]})
        self.one(bool | str, True, True)
        self.refuse(int | str, [1])

    def test_records(self):
        self.one(Point, {"x": 1, "tags": ["a"]}, Point(1.0, 0.5, ["a"]))
        self.refuse(Point, {"y": 1})
        self.refuse(Point, {"x": 1, "z": 1})
        self.one(Loose, {"when": "2026-01-01"}, {"when": datetime.date(2026, 1, 1)})
        self.one(Loose, {}, {})
        schema, _ = check(lambda: None)
        self.assertEqual(schema, {"type": "object", "additionalProperties": False})

    @unittest.skipIf(sys.version_info < (3, 11), "typing.NotRequired is new in Python 3.11")
    def test_keys_that_may_be_missing(self):
        self.one(Address, {"street": "Elm"}, {"street": "Elm"})
        self.refuse(Address, {"number": 5})

    def test_records_that_contain_themselves(self):
        tree = {"name": "a", "children": [{"name": "b", "children": [{"name": "c"}]}]}
        self.one(Node, tree, Node("a", [Node("b", [Node("c")])]), {"$ref": "#/$defs/Node"})

    @unittest.skipIf(sys.version_info < (3, 12), "the type statement is new in Python 3.12")
    def test_type_statement(self):
        scope = {}
        exec("type Percent = int", scope)
        self.one(scope["Percent"], 5, 5, {"type": "integer"})

    def test_details(self):
        self.one(
            Annotated[int, Field("How many", ge=1, maximum=9)],
            5,
            5,
            {"type": "integer", "description": "How many", "minimum": 1, "maximum": 9},
        )
        self.one(
            Annotated[str, "A name", Field(max_length=3, pattern="^a", format_="email")],
            "a@b",
            "a@b",
            {
                "type": "string",
                "description": "A name",
                "maxLength": 3,
                "pattern": "^a",
                "format": "email",
            },
        )
        self.one(Annotated[str, {"const": "x"}], "x", "x", {"type": "string", "const": "x"})
        self.refuse(Annotated[int, Field(gt=5)], 5)
        self.assertIn("minimum", repr(Field(minimum=1)))

    def test_what_json_cannot_express(self):
        for hint in (types.ModuleType, collections.abc.Callable, dict[int, str], sqlite3.Row):
            with self.subTest(hint), self.assertRaises(HintError):
                self.one(hint, 1, 1)


class Signatures(unittest.TestCase):
    def test_defaults(self):
        def function(a, b: int = 5, c: str | None = None, d: int | None = 7, *, e=(1, 2)):
            pass

        schema, convert = check(function, {"a": "First.", "c": "Third."})
        self.assertEqual(schema["required"], ["a"])
        self.assertEqual(
            schema["properties"],
            {
                "a": {"description": "First."},
                "b": {"type": "integer", "default": 5},
                "c": {"type": "string", "description": "Third."},
                "d": {"type": ["integer", "null"], "default": 7},
                "e": {"default": (1, 2)},
            },
        )
        self.assertEqual(convert(a=1, b=2.0), {"a": 1, "b": 2})

    def test_optional_choices_lose_their_null(self):
        def function(
            a: Literal["x", "y"] | None = None,
            b: list[int] | None = None,
            c: int | list[int] | None = None,
            d: Point | None = None,
        ):
            pass

        properties = check(function)[0]["properties"]
        self.assertEqual(properties["a"], {"type": "string", "enum": ["x", "y"]})
        self.assertEqual(properties["b"], {"type": "array", "items": {"type": "integer"}})
        self.assertEqual(len(properties["c"]["anyOf"]), 2)
        self.assertEqual(properties["d"]["type"], "object")

    def test_defaults_that_are_no_json(self):
        def function(when: datetime.date = datetime.date.min, kind: Level = Level.LOW):
            pass

        properties = check(function)[0]["properties"]
        self.assertNotIn("default", properties["when"])
        self.assertEqual(properties["kind"]["default"], Level.LOW.value)

    def test_context_and_keywords(self):
        def function(ctx, from_: str, class_: str = "a", plain_: str = "b"):
            pass

        found = hints.parameters(function, {})
        self.assertEqual(found.context, "ctx")
        self.assertEqual(list(found.schema["properties"]), ["from", "class", "plain_"])
        self.assertEqual(found.convert({"from": "x", "class": "y"}), {"from_": "x", "class_": "y"})

        def other(link: Context, a: int):
            pass

        self.assertEqual(hints.parameters(other, {}).context, "link")

    def test_more_arguments(self):
        def function(a: int, **others):
            pass

        schema, convert = check(function)
        self.assertNotIn("additionalProperties", schema)
        self.assertEqual(convert(a=1, b=2), {"a": 1, "b": 2})

    def test_methods_and_objects(self):
        class Adder:
            def __call__(self, a: int, b: int = 1):
                pass

            def method(self, c: int):
                pass

        self.assertEqual(list(check(Adder())[0]["properties"]), ["a", "b"])
        self.assertEqual(list(check(Adder().method)[0]["properties"]), ["c"])

    def test_decorated_functions(self):
        import functools

        def original(a: int):
            pass

        @functools.wraps(original)
        def wrapper(*args, **kwargs):
            return original(*args, **kwargs)

        self.assertEqual(list(check(wrapper)[0]["properties"]), ["a"])

    def test_mistakes_are_explained(self):
        def positional(a, /):
            pass

        def many(*a):
            pass

        def missing(a: int):
            pass

        missing.__annotations__["a"] = "NotImported"

        def wrong(when: types.ModuleType):
            pass

        for function, text in (
            (positional, "before /"),
            (many, r"\*args"),
            (missing, "type checkers only"),
            (wrong, "parameter when"),
            (len, "not written in Python"),
        ):
            with self.subTest(text), self.assertRaisesRegex(HintError, text):
                hints.parameters(function, {})

    def test_hints_for_type_checkers_only(self):
        """``Context`` is often imported in an ``if TYPE_CHECKING`` block."""
        scope = {"__name__": "other"}
        source = "from __future__ import annotations\ndef f(link: Context, a: int): pass"
        exec(source, scope)
        self.assertEqual(hints.parameters(scope["f"], {}).context, "link")

    def test_results(self):
        def result(hint):
            def function():
                pass

            function.__annotations__ = {"return": hint}
            return hints.result_schema(function)

        for hint in (str, None, Any, object, content.Image, content.Result, list[content.Text]):
            with self.subTest(hint):
                self.assertIsNone(result(hint))
        self.assertEqual(result(int), {"type": "integer"})
        self.assertEqual(result(list[str]), {"type": "array", "items": {"type": "string"}})
        self.assertEqual(result(datetime.datetime), {"type": "string"})  # any time is fine
        self.assertEqual(
            result(Point),
            {
                "type": "object",
                "properties": {
                    "x": {"type": "number"},
                    "y": {"type": "number"},
                    "tags": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["x", "y", "tags"],
            },
        )
        self.assertIn("$defs", result(Node))


class Pair(NamedTuple):
    left: int
    right: str


class Results(unittest.TestCase):
    def test_plain(self):
        moment = datetime.datetime(2026, 1, 2, 3, 4, tzinfo=datetime.timezone.utc)
        row = sqlite3.connect(":memory:")
        self.addCleanup(row.close)
        row.row_factory = sqlite3.Row
        for value, expected in (
            (None, None),
            (True, True),
            ("a", "a"),
            (Color.RED, "red"),
            (Level.HIGH, 2),
            (1.5, 1.5),
            (float("nan"), None),
            (float("inf"), None),
            ((1, 2), [1, 2]),
            ({"b", "a"}, ["a", "b"]),
            ({1: "a", None: "b", False: "c"}, {"1": "a", "null": "b", "false": "c"}),
            ({Level.LOW: 1}, {"1": 1}),
            (Pair(1, "a"), {"left": 1, "right": "a"}),
            (Point(1, 2, ["x"]), {"x": 1, "y": 2, "tags": ["x"]}),
            (moment, "2026-01-02T03:04:00+00:00"),
            (moment.date(), "2026-01-02"),
            (pathlib.PurePosixPath("/a/b"), "/a/b"),
            (uuid.UUID(int=1), "00000000-0000-0000-0000-000000000001"),
            (decimal.Decimal("1.10"), "1.10"),
            (row.execute("SELECT 1 AS a, 'x' AS b").fetchone(), {"a": 1, "b": "x"}),
        ):
            with self.subTest(repr(value)):
                self.assertEqual(content.plain(value), expected)
        # Without a time zone, it is the local time that is meant.
        self.assertRegex(content.plain(datetime.datetime(2026, 1, 2)), r"^2026-01-02T.*[+-]\d\d:")

    def test_what_cannot_be_returned(self):
        circle = []
        circle.append(circle)
        with self.assertRaisesRegex(ValueError, "contains itself"):
            content.plain(circle)
        with self.assertRaisesRegex(TypeError, "bytes cannot"):
            content.plain(b"x")
        with self.assertRaisesRegex(TypeError, "of the type Results cannot be returned"):
            content.plain(self)

    def test_to_result(self):
        def result(value, structured=False):
            return content.to_result(value, structured=structured)

        def text(value):
            return [{"type": "text", "text": value}]

        self.assertEqual(result("a"), {"content": text("a"), "isError": False})
        self.assertEqual(result(None)["content"], text("Done."))
        self.assertEqual(result({"a": "é"})["content"], text('{"a": "é"}'))
        self.assertNotIn("structuredContent", result({"a": 1}))
        self.assertEqual(
            result([1, 2], structured=True),
            {"content": text("[1, 2]"), "structuredContent": [1, 2], "isError": False},
        )
        full = content.Result("Two notes", data={"n": 2}, meta={"x/y": 1})
        self.assertEqual(
            result(full),
            {
                "content": text("Two notes"),
                "structuredContent": {"n": 2},
                "isError": False,
                "_meta": {"x/y": 1},
            },
        )
        self.assertEqual(result(content.Result(data=[1]))["content"], text("[1]"))
        failed = result(content.Result("No", error=True), structured=True)
        self.assertEqual(failed, {"content": text("No"), "isError": True})

    def test_content(self):
        png = b"\x89PNG\r\n\x1a\n0"
        blocks = content.blocks(
            [
                "Look:",
                content.Image(png, audience="user", priority=0.5),
                content.Text("a", audience=["user", "assistant"]),
                {"n": 1},
                content.Link("file:///a/b.txt", size=5, mime_type="text/plain"),
                content.Embedded("note://1", "text"),
                content.Embedded("note://2", b"\x00", "application/x"),
            ]
        )
        self.assertEqual(blocks[0], {"type": "text", "text": "Look:"})
        self.assertEqual(blocks[1]["mimeType"], "image/png")
        self.assertEqual(blocks[1]["annotations"], {"audience": ["user"], "priority": 0.5})
        self.assertEqual(blocks[2]["annotations"], {"audience": ["user", "assistant"]})
        self.assertEqual(blocks[3]["text"], '{"n": 1}')
        self.assertEqual(
            blocks[4],
            {
                "type": "resource_link",
                "uri": "file:///a/b.txt",
                "name": "b.txt",
                "mimeType": "text/plain",
                "size": 5,
            },
        )
        self.assertEqual(blocks[5]["resource"], {"uri": "note://1", "text": "text"})
        self.assertEqual(
            blocks[6]["resource"], {"uri": "note://2", "mimeType": "application/x", "blob": "AA=="}
        )

    def test_media_types_are_recognised(self):
        for start, kind, mime_type in (
            (b"\xff\xd8\xff\xe0", content.Image, "image/jpeg"),
            (b"GIF89a", content.Image, "image/gif"),
            (b"RIFF....WEBPVP8 ", content.Image, "image/webp"),
            (b"\x00\x00\x00\x20ftypavif", content.Image, "image/avif"),
            (b"RIFF....WAVEfmt ", content.Audio, "audio/wav"),
            (b"OggS", content.Audio, "audio/ogg"),
            (b"ID3\x03", content.Audio, "audio/mpeg"),
            (b"\xff\xfb\x90", content.Audio, "audio/mpeg"),
            (b"fLaC", content.Audio, "audio/flac"),
            (b"\x00\x00\x00\x20ftypM4A ", content.Audio, "audio/mp4"),
        ):
            with self.subTest(mime_type):
                self.assertEqual(kind(start).mime_type, mime_type)
        with self.assertRaisesRegex(ValueError, "pass mime_type to Image"):
            content.Image(b"what?")
        self.assertEqual(content.Image(b"what?", "image/x").mime_type, "image/x")

    def test_clean(self):
        for noisy, clean in (
            ("plain\ttext\n", "plain\ttext\n"),
            ("\x1b[1;31mred\x1b[0m", "red"),
            ("\x1b]0;title\x07done", "done"),
            ("\x1b]8;;http://x\x1b\\link\x1b]8;;\x1b\\", "link"),
            ("a\x00b\x07c\x7f", "abc"),
            ("half \ud83d pair", "half  pair"),
            ("whole \U0001f600 pair", "whole \U0001f600 pair"),
        ):
            with self.subTest(repr(noisy)):
                self.assertEqual(content.clean(noisy), clean)

    def test_shorten(self):
        self.assertEqual(content.shorten("abc", 3), "abc")
        short = content.shorten("x" * 100, 40)
        self.assertTrue(short.startswith("x" * 40 + "\n[60 more characters"))
        lines = "\n".join(["123456789"] * 10)
        self.assertTrue(content.shorten(lines, 45).startswith("123456789\n" * 4 + "[60 more"))

    def test_finish_for_old_clients(self):
        result = {
            "content": [
                {"type": "text", "text": "abcdef"},
                {"type": "text", "text": "\x1b[1mghi"},
                {"type": "audio", "data": "", "mimeType": "audio/wav"},
                {"type": "resource_link", "uri": "a://b", "name": "b"},
            ],
            "structuredContent": [1],
        }
        kinds = {}
        for version in ("2026-07-28", "2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"):
            finished = content.finish(result, version, 100)
            kinds[version] = [block["type"] for block in finished["content"]]
            self.assertEqual("structuredContent" in finished, version == "2026-07-28")
        self.assertEqual(kinds["2026-07-28"], ["text", "text", "audio", "resource_link"])
        self.assertEqual(kinds["2025-06-18"], kinds["2026-07-28"])
        self.assertEqual(kinds["2025-03-26"], ["text", "text", "audio", "text"])
        self.assertEqual(kinds["2024-11-05"], ["text", "text", "text", "text"])
        record = {"content": [], "structuredContent": {"a": 1}}
        self.assertIn("structuredContent", content.finish(record, "2025-06-18", 100))
        self.assertNotIn("structuredContent", content.finish(record, "2025-03-26", 100))
        # The limit is for all texts together.
        finished = content.finish(result, "2026-07-28", 8)
        self.assertEqual(finished["content"][0]["text"], "abcdef")
        self.assertTrue(finished["content"][1]["text"].startswith("gh\n[1 more"))
        self.assertEqual(result["content"][1]["text"], "\x1b[1mghi")  # not changed itself


class Tools(unittest.TestCase):
    def test_definition_of_a_function(self):
        @tool(read_only=True, open_world=False, title="Add", timeout=5, meta={"a/b": 1})
        def add(a: float, b: float = 1) -> float:
            """Adds two numbers.

            Args:
                a: The first one.
            """
            return a + b

        [found] = item.items_of(add)
        self.assertEqual(add(1, 2), 3)  # still an ordinary function
        self.assertEqual(
            found.definition(),
            {
                "name": "add",
                "title": "Add",
                "description": "Adds two numbers.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "a": {"type": "number", "description": "The first one."},
                        "b": {"type": "number", "default": 1},
                    },
                    "required": ["a"],
                    "additionalProperties": False,
                },
                "outputSchema": {"type": "number"},
                "annotations": {"readOnlyHint": True, "openWorldHint": False},
                "_meta": {"a/b": 1},
            },
        )
        self.assertEqual(found.extra(), {"timeout": 5})
        definitions.check("tool", found.definition())
        result = found.handle({"a": 1}, FakeContext())
        self.assertEqual(result["structuredContent"], 2.0)

    def test_definition_of_a_class(self):
        class ReadFile(Tool):
            """Reads a file."""

            destructive = False

            def run(self, name: str) -> str:
                """Not this text.

                Args:
                    name: Which one.
                """
                return name

        class HttpHead(Tool):
            def run(self):
                """Asks a server."""

        definition = ReadFile().definition()
        self.assertEqual(definition["name"], "read_file")
        self.assertEqual(definition["description"], "Reads a file.")
        self.assertEqual(
            definition["inputSchema"]["properties"]["name"]["description"], "Which one."
        )
        self.assertEqual(HttpHead().definition()["description"], "Asks a server.")
        self.assertIn("read_file", repr(ReadFile()))
        with self.assertRaisesRegex(TypeError, "needs a method named run"):
            type("Empty", (Tool,), {})()

    def test_schemas_by_hand(self):
        class Raw(Tool):
            """Takes everything."""

            input_schema = {"type": "object", "properties": {"a": {"const": 1}}}
            output_schema = {"type": "object"}

            def run(self, **arguments):
                return arguments

        raw = Raw()
        self.assertEqual(raw.definition()["inputSchema"], Raw.input_schema)
        self.assertEqual(raw.handle({"a": 1}, FakeContext())["structuredContent"], {"a": 1})

    def test_names(self):
        for name, expected in (
            ("Word", "word"),
            ("WordCount", "word_count"),
            ("HTTPStatus", "http_status"),
            ("ReadURL", "read_url"),
            ("Mp3Player", "mp3_player"),
        ):
            self.assertEqual(item.snake_case(name), expected)

    def test_unknown_options(self):
        for option in ("readonly", "run", "_analysis", "key"):
            with self.subTest(option), self.assertRaisesRegex(TypeError, "no option"):
                FunctionTool(len, **{option: 1})

    def test_async_and_context(self):
        async def wait(ctx, a: int):
            import asyncio

            await asyncio.sleep(0)
            return f"{ctx.client} {a}"

        result = FunctionTool(wait).handle({"a": 1}, FakeContext(client="chat"))
        self.assertEqual(result["content"][0]["text"], "chat 1")

    def test_values_that_only_python_refuses(self):
        def when(moment: datetime.datetime):
            pass

        with self.assertRaisesRegex(ToolError, "An argument cannot be used: .*month"):
            FunctionTool(when).handle({"moment": "2026-13-01T10:00"}, FakeContext())


class Modules(ServerCase):
    def write(self, text, name="plugin.py"):
        path = os.path.join(self.tempdir(), name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as file:
            file.write(text)
        return path

    def test_what_a_module_offers(self):
        path = self.write(
            """
from hallway import Tool, tool
from hallway.tools.builtin import now

@tool
def first(): pass

@tool
def _hidden(): pass

class Base(Tool):
    abstract = True
    def run(self): pass

class Second(Base): pass

class Third(Base):
    def __init__(self, name):
        self.name = name
        super().__init__()

a, b = Third("third_a"), Third("third_b")
again = first
"""
        )
        module = loader.load_module(path, "hallway_test_offers")
        self.addCleanup(sys.modules.pop, "hallway_test_offers")
        names = [found.key for found in item.collect(module)]
        self.assertEqual(names, ["now", "first", "third_a", "third_b", "second"])

    def test_a_module_with_a_mistake(self):
        path = self.write("import nothing_like_this")
        with self.assertRaises(ImportError):
            loader.load_module(path, "hallway_test_mistake")
        self.assertNotIn("hallway_test_mistake", sys.modules)

    def test_directories(self):
        path = self.write("from .other import value", "package/__init__.py")
        folder = os.path.dirname(path)
        with open(os.path.join(folder, "other.py"), "w", encoding="utf-8") as file:
            file.write("value = 5")
        name = loader.module_name(folder)
        module = loader.load_module(folder, name)
        for loaded in (name, f"{name}.other"):
            self.addCleanup(sys.modules.pop, loaded)
        self.assertEqual(module.value, 5)

    def test_changes_within_a_second(self):
        """Python's own check of compiled files would not notice this change."""
        path = self.write("value = 1")
        times = os.stat(path)
        self.assertEqual(loader.load_module(path, "hallway_test_change").value, 1)
        with open(path, "w", encoding="utf-8") as file:
            file.write("value = 2")
        os.utime(path, (times.st_atime, times.st_mtime))
        self.assertEqual(loader.load_module(path, "hallway_test_change").value, 2)
        self.addCleanup(sys.modules.pop, "hallway_test_change")

    def test_needs_are_read_without_running_anything(self):
        for source, expected in (
            ("raise SystemExit", {}),
            ('NEEDS = {"read": ["~"]}\nraise SystemExit', {"read": ["~"]}),
            ('NEEDS: dict = {"network": True}', {"network": True}),
            ("if True:\n    NEEDS = 5", {}),
        ):
            with self.subTest(source):
                self.assertEqual(loader.read_needs(self.write(source)), expected)
        with self.assertRaisesRegex(ValueError, "line 2: NEEDS must be written out"):
            loader.read_needs(self.write('x = 1\nNEEDS = {"read": [x]}'))
        with self.assertRaises(SyntaxError):
            loader.read_needs(self.write("def"))

    def test_module_names(self):
        self.assertEqual(loader.module_name("/a/my-tools.py"), "hallway_plugin_my_tools")

    def test_items(self):
        with self.assertRaisesRegex(ToolError, "tool bad: parameter a: .* is not a type"):

            def bad(a: types.ModuleType):
                pass

            item.describe(FunctionTool(bad))


class Failures(ServerCase):
    def test_explain(self):
        try:
            compile("a = = 1", "/x/plugin.py", "exec")
        except SyntaxError as exc:
            self.assertEqual(explain(exc), "SyntaxError in line 1 of plugin.py: invalid syntax")
        for exc, text in (
            (ToolError("No."), "No."),
            (KeyError("a"), "KeyError: 'a'"),
            (ValueError(), "ValueError"),
            (SystemExit(1), "It ended itself (sys.exit) instead of returning something."),
        ):
            self.assertEqual(explain(exc), text)

    def test_trace_begins_in_the_plugin(self):
        def fail():
            raise KeyError("x")

        try:
            FunctionTool(fail).handle({}, FakeContext())
        except KeyError as exc:
            # The framework would have caught it. Leave out the line above.
            lines = trace(exc.with_traceback(exc.__traceback__.tb_next)).splitlines()
        self.assertIn("in fail", lines[1])
        self.assertEqual(lines[-1], "KeyError: 'x'")

    def test_duration(self):
        self.assertEqual(duration(1), "1 second")
        self.assertEqual(duration(1.5), "1.5 seconds")
        self.assertEqual(duration(30), "30 seconds")


if __name__ == "__main__":
    unittest.main()
