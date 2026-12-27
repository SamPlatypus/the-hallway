"""JSON Schema validation.

Set ``JSON_SCHEMA_SUITE`` to a copy of the official JSON-Schema-Test-Suite to
run that as well. It is not part of this repository because of its size.
"""

from __future__ import annotations

import json
import os
import unittest
from typing import ClassVar

from hallway.registry.references import follow, look_up
from hallway.registry.schema import DIALECT_07, DIALECT_2020, Schema, SchemaError

SEARCH = {
    "type": "object",
    "properties": {
        "query": {"type": "string", "minLength": 1},
        "limit": {"type": "integer", "minimum": 1, "maximum": 50},
        "order": {"enum": ["newest", "oldest"]},
        "tags": {"type": "array", "items": {"type": "string"}, "uniqueItems": True},
    },
    "required": ["query"],
    "additionalProperties": False,
}


class Messages(unittest.TestCase):
    """What a language model reads when it called a tool in a wrong way."""

    def assertProblems(self, schema, value, *expected):
        self.assertEqual([str(p) for p in Schema(schema).problems(value)], list(expected))

    def test_correct_values_have_no_problems(self):
        for value in ({"query": "x"}, {"query": "x", "limit": 5.0, "tags": ["a", "b"]}):
            self.assertProblems(SEARCH, value)

    def test_every_problem_is_listed_with_its_place(self):
        self.assertProblems(
            SEARCH,
            {"limit": "5", "order": "new", "tags": ["a", 7, "a"]},
            'missing required property "query"',
            'limit: expected integer, got string "5"',
            'order: must be one of "newest", "oldest"; got "new"',
            'tags: items 0 and 2 are equal: "a"',
            "tags[1]: expected string, got integer 7",
        )

    def test_misspelled_names_get_a_suggestion(self):
        self.assertProblems(
            SEARCH,
            {"query": "x", "Limit": 5},
            'unknown property "Limit"; did you mean "limit"?',
        )
        self.assertProblems(
            SEARCH,
            {"query": "x", "colour": 5},
            'unknown property "colour"; allowed are "limit", "order", "query", "tags"',
        )
        nothing = {"type": "object", "properties": {}, "additionalProperties": False}
        self.assertProblems(nothing, {"x": 1}, 'unknown property "x"; no properties are allowed')

    def test_alternatives(self):
        self.assertProblems(
            {"anyOf": [{"type": "integer"}, {"type": "null"}]},
            "many",
            'expected integer or null, got string "many"',
        )
        self.assertProblems(
            {"anyOf": [{"type": "integer", "maximum": 9}, {"type": "null"}]},
            10,
            "must be at most 9; got 10",
        )
        forms = {
            "oneOf": [
                {"type": "object", "required": ["path"]},
                {"type": "object", "required": ["url"]},
            ]
        }
        self.assertProblems(
            forms,
            {},
            'matches none of the allowed forms: (1) missing required property "path"; '
            '(2) missing required property "url"',
        )
        self.assertProblems(
            forms,
            {"path": "a", "url": "b"},
            "must match only one form, but matches forms 1 and 2",
        )

    def test_formats_and_patterns(self):
        self.assertProblems(
            {"type": "string", "format": "date"},
            "31.12.2026",
            '"31.12.2026" is not a valid date, such as 2026-12-31',
        )
        self.assertProblems(
            {"pattern": "^[a-z]+$"}, "A1", '"A1" does not match the pattern ^[a-z]+$'
        )

    def test_long_values_are_shortened(self):
        message = str(Schema({"type": "integer"}).problems("x" * 5000)[0])
        self.assertLess(len(message), 120)

    def test_the_number_of_problems_is_limited(self):
        problems = Schema({"items": {"type": "string"}}).problems(list(range(100)), limit=5)
        self.assertEqual(len(problems), 5)


class Values(unittest.TestCase):
    def assertValid(self, schema, *values):
        for value in values:
            with self.subTest(value=value):
                self.assertTrue(Schema(schema).is_valid(value))

    def assertInvalid(self, schema, *values):
        for value in values:
            with self.subTest(value=value):
                self.assertFalse(Schema(schema).is_valid(value))
                self.assertTrue(Schema(schema).problems(value))

    def test_numbers(self):
        self.assertValid({"type": "integer"}, 1, 1.0, -0.0, 10**30)
        self.assertInvalid({"type": "integer"}, 1.5, True, "1", None, float("inf"))
        self.assertInvalid({"type": "number"}, False)
        self.assertValid({"multipleOf": 0.01}, 0.07, 19.99, 3, 1e300)
        self.assertInvalid({"multipleOf": 0.01}, 0.075, float("inf"))

    def test_equality_is_that_of_json(self):
        self.assertInvalid({"const": 1}, True)
        self.assertInvalid({"enum": [False]}, 0)
        self.assertValid({"const": 1}, 1.0)
        self.assertValid({"uniqueItems": True}, [1, True, "1", [1], {"a": 1}, {"a": True}])
        self.assertInvalid({"uniqueItems": True}, [{"a": 1, "b": 2}, {"b": 2, "a": 1}])

    def test_formats(self):
        valid = {
            "date-time": ["2026-02-28T23:59:59.5+01:00", "1990-12-31T23:59:60Z"],
            "email": ["a.b+c@example.org", '"a b"@example.org', "x@[127.0.0.1]"],
            "uri": ["file:///a/b%20c", "urn:isbn:1", "https://u@h:1/x?y#z", "http://[::1]/"],
            "uuid": ["123E4567-e89b-12d3-a456-426614174000"],
            "ipv4": ["10.0.0.1"],
            "ipv6": ["::ffff:1.2.3.4"],
            "duration": ["P1Y2M3DT4H", "P2W"],
            "regex": [r"^\d+$"],
            "something-else": ["anything"],
        }
        invalid = {
            "date": ["2026-02-29", "2026-13-01", "26-01-01"],
            "date-time": ["2026-01-01 10:00:00Z", "2026-01-01T10:00:00", "2026-01-01T24:00:00Z"],
            "time": ["12:00:60Z"],
            "email": ["a@b@c", "nobody", "a@-x.org"],
            "uri": ["/only/a/path", "file:///a b", "http://[::x]/"],
            "ipv4": ["1.2.3", "01.2.3.4", "1.2.3.256", "1.2.3.4."],
            "duration": ["P", "PT", "P1D2W"],
            "hostname": ["-a", "a..b", "x" * 64],
        }
        for name, texts in valid.items():
            self.assertValid({"format": name}, *texts, 5)
        for name, texts in invalid.items():
            self.assertInvalid({"format": name}, *texts)
        self.assertTrue(Schema({"format": "date"}, formats=False).is_valid("no date"))


class Structure(unittest.TestCase):
    def test_references(self):
        tree = {
            "$defs": {
                "node": {
                    "type": "object",
                    "properties": {"children": {"items": {"$ref": "#/$defs/node"}}},
                    "required": ["name"],
                }
            },
            "$ref": "#/$defs/node",
        }
        schema = Schema(tree)
        self.assertTrue(schema.is_valid({"name": "a", "children": [{"name": "b"}]}))
        self.assertEqual(
            str(schema.problems({"name": "a", "children": [{}]})[0]),
            'children[0]: missing required property "name"',
        )

    def test_other_documents_are_never_downloaded(self):
        document = {"$ref": "http://127.0.0.1:9/schema.json"}
        with self.assertRaisesRegex(SchemaError, "never downloaded"):
            Schema(document)
        known = {"http://127.0.0.1:9/schema.json": {"type": "integer"}}
        self.assertFalse(Schema(document, documents=known).is_valid("x"))

    def test_mistakes_in_schemas_are_located(self):
        cases = (
            ({"properties": {"a": {"type": "int"}}}, "at #/properties/a"),
            ({"properties": {"a/b": {"minimum": "1"}}}, "minimum must be a number"),
            ({"$ref": "#/$defs/missing"}, "leads nowhere"),
            ({"items": [{"type": "string"}]}, "prefixItems"),
            ({"required": "name"}, "a list of strings"),
            ({"pattern": "("}, "not closed"),
            ({"$schema": "http://json-schema.org/draft-04/schema#"}, "unsupported schema dialect"),
            ({"anyOf": []}, "not empty"),
            ([], "a schema must be an object or a boolean"),
        )
        for document, message in cases:
            with self.subTest(document=document), self.assertRaises(SchemaError) as caught:
                Schema(document)
            self.assertIn(message, str(caught.exception))

    def test_both_dialects(self):
        old = {"items": [{"type": "integer"}], "additionalItems": False}
        self.assertFalse(Schema({"$schema": DIALECT_07 + "#", **old}).is_valid([1, 2]))
        new = {"prefixItems": [{"type": "integer"}], "items": False}
        self.assertFalse(Schema({"$schema": DIALECT_2020, **new}).is_valid([1, 2]))
        self.assertTrue(Schema(new).is_valid([1]))

    def test_unevaluated_properties(self):
        schema = Schema(
            {
                "allOf": [{"properties": {"a": {}}}],
                "anyOf": [{"properties": {"b": {"const": 1}}}, {"properties": {"c": {}}}],
                "unevaluatedProperties": False,
            }
        )
        self.assertTrue(schema.is_valid({"a": 1, "b": 1, "c": 1}))
        self.assertFalse(schema.is_valid({"b": 2}))
        self.assertFalse(schema.is_valid({"d": 1}))

    def test_bounds(self):
        deep = {}
        for _ in range(100):
            deep = {"items": deep}
        with self.assertRaisesRegex(SchemaError, "nested too deeply"):
            Schema(deep)
        with self.assertRaisesRegex(SchemaError, "too large"):
            Schema({"anyOf": [{"type": "string"} for _ in range(6000)]})
        # Every level doubles the work, so this must stop at some point.
        bomb = {"$defs": {"x": {"items": {"allOf": [{"$ref": "#/$defs/x"}] * 2}}}}
        bomb["$ref"] = "#/$defs/x"
        value = []
        for _ in range(40):
            value = [value]
        self.assertIn("too large", str(Schema(bomb).problems(value)[0]))
        endless = {"$defs": {"x": {"$ref": "#/$defs/x"}}, "$ref": "#/$defs/x"}
        self.assertFalse(Schema(endless).is_valid(1))


class References(unittest.TestCase):
    DOCUMENT: ClassVar = {
        "$defs": {
            "a": {"type": "string"},
            "b/c ~": {"$ref": "#/$defs/a"},
            "me": {"$ref": "#/$defs/me"},
        },
        "anyOf": [{"const": 1}, {"$ref": "#/$defs/b~1c%20~0"}],
        "nothing": None,
    }

    def test_look_up(self):
        for reference, expected in (
            ("#", self.DOCUMENT),
            ("#/$defs/a", {"type": "string"}),
            ("#/$defs/b~1c%20~0", {"$ref": "#/$defs/a"}),
            ("#/anyOf/0/const", 1),
            ("#/anyOf/2", None),
            ("#/anyOf/-1", None),
            ("#/anyOf/x", None),
            ("#/$defs/no/more", None),
            ("#/$defs/a/type/x", None),
            ("#anchor", None),
            ("https://example.org/#/$defs/a", None),
            ("$defs/a", None),
            (5, None),
        ):
            with self.subTest(reference):
                self.assertEqual(look_up(reference, self.DOCUMENT), expected)

    def test_follow(self):
        for schema, expected in (
            ({"type": "null"}, {"type": "null"}),
            (True, True),
            ({"$ref": "#/anyOf/1"}, {"type": "string"}),  # two more on the way
            ({"$ref": "#/$defs/me"}, None),
            ({"$ref": "#/$defs/no"}, None),
        ):
            with self.subTest(schema):
                self.assertEqual(follow(schema, self.DOCUMENT), expected)


@unittest.skipUnless(os.environ.get("JSON_SCHEMA_SUITE"), "JSON_SCHEMA_SUITE is not set")
class OfficialSuite(unittest.TestCase):
    #: Needs meta-schemas that are not part of a schema, which we do not load.
    SKIPPED = ("vocabulary.json", "metaschema", "remote ref, containing refs itself")

    def run_draft(self, draft, dialect):
        suite = os.environ["JSON_SCHEMA_SUITE"]
        documents = {}
        remotes = os.path.join(suite, "remotes")
        for directory, _, files in os.walk(remotes):
            for name in files:
                path = os.path.join(directory, name)
                uri = "http://localhost:1234/" + os.path.relpath(path, remotes)
                with open(path, encoding="utf-8") as file:
                    documents[uri] = json.load(file)
        folder = os.path.join(suite, "tests", draft)
        checked = 0
        for name in sorted(os.listdir(folder)):
            if not name.endswith(".json"):
                continue
            with open(os.path.join(folder, name), encoding="utf-8") as file:
                groups = json.load(file)
            for group in groups:
                document = group["schema"]
                text = json.dumps([name, group["description"], document])
                if any(word in text for word in self.SKIPPED) or dialect in text.replace(
                    f'"$schema": "{dialect}', ""
                ):
                    continue
                if isinstance(document, dict):
                    document = {"$schema": dialect, **document}
                schema = Schema(document, formats=False, documents=documents)
                for case in group["tests"]:
                    with self.subTest(f"{name}: {group['description']}: {case['description']}"):
                        self.assertEqual(schema.is_valid(case["data"]), case["valid"])
                        self.assertEqual(not schema.problems(case["data"]), case["valid"])
                        checked += 1
        self.assertGreater(checked, 800)

    def test_draft_2020_12(self):
        self.run_draft("draft2020-12", DIALECT_2020)

    def test_draft_07(self):
        self.run_draft("draft7", DIALECT_07)


if __name__ == "__main__":
    unittest.main()
