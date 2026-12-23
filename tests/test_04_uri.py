"""Addresses and address templates."""

from __future__ import annotations

import time
import unittest

from hallway.protocol import uri
from hallway.protocol.uri_template import Template, TemplateError
from hallway.registry.formats import FORMATS

# The variables and examples of RFC 6570, section 3.2.
VALUES = {
    "count": ["one", "two", "three"],
    "dom": ["example", "com"],
    "dub": "me/too",
    "hello": "Hello World!",
    "half": "50%",
    "var": "value",
    "who": "fred",
    "base": "http://example.com/home/",
    "path": "/foo/bar",
    "list": ["red", "green", "blue"],
    "keys": {"semi": ";", "dot": ".", "comma": ","},
    "v": "6",
    "x": "1024",
    "y": "768",
    "empty": "",
    "empty_keys": {},
}
EXAMPLES = {
    # Simple strings
    "{var}": "value",
    "{hello}": "Hello%20World%21",
    "{half}": "50%25",
    "O{empty}X": "OX",
    "O{undef}X": "OX",
    "{x,y}": "1024,768",
    "?{x,empty}": "?1024,",
    "?{x,undef}": "?1024",
    "?{undef,y}": "?768",
    "{var:3}": "val",
    "{var:30}": "value",
    "{list}": "red,green,blue",
    "{list*}": "red,green,blue",
    "{keys}": "semi,%3B,dot,.,comma,%2C",
    "{keys*}": "semi=%3B,dot=.,comma=%2C",
    # Reserved characters are allowed
    "{+hello}": "Hello%20World!",
    "{+half}": "50%25",
    "{base}index": "http%3A%2F%2Fexample.com%2Fhome%2Findex",
    "{+base}index": "http://example.com/home/index",
    "{+path}/here": "/foo/bar/here",
    "up{+path}{var}/here": "up/foo/barvalue/here",
    "{+x,hello,y}": "1024,Hello%20World!,768",
    "{+path:6}/here": "/foo/b/here",
    "{+keys*}": "semi=;,dot=.,comma=,",
    # Fragments, labels, path segments
    "{#path,x}/here": "#/foo/bar,1024/here",
    "foo{#empty}": "foo#",
    "foo{#undef}": "foo",
    "www{.dom*}": "www.example.com",
    "X{.list}": "X.red,green,blue",
    "X{.empty_keys}": "X",
    "{/who,dub}": "/fred/me%2Ftoo",
    "{/var:1,var}": "/v/value",
    "{/list*,path:4}": "/red/green/blue/%2Ffoo",
    # Parameters
    "{;x,y,empty}": ";x=1024;y=768;empty",
    "{;v,empty,who}": ";v=6;empty;who=fred",
    "{;list*}": ";list=red;list=green;list=blue",
    "{?x,y,empty}": "?x=1024&y=768&empty=",
    "{?x,y,undef}": "?x=1024&y=768",
    "{?var:3}": "?var=val",
    "{?list}": "?list=red,green,blue",
    "{?list*}": "?list=red&list=green&list=blue",
    "{?keys*}": "?semi=%3B&dot=.&comma=%2C",
    "?fixed=yes{&x}": "?fixed=yes&x=1024",
    "{&var:3}": "&var=val",
}


class Expanding(unittest.TestCase):
    def test_the_examples_of_the_standard(self):
        for text, expected in EXAMPLES.items():
            with self.subTest(text):
                self.assertEqual(Template(text).expand(VALUES), expected)

    def test_other_letters_and_values(self):
        template = Template("notes://{name}{?page,tag*}")
        self.assertEqual(
            template.expand({"name": "Übung 1/2", "page": 3, "tag": ["ä", "b"]}),
            "notes://%C3%9Cbung%201%2F2?page=3&tag=%C3%A4&tag=b",
        )
        self.assertEqual(template.expand({"name": True}), "notes://true")

    def test_mistakes(self):
        for text in (
            "{",
            "a}b",
            "{}",
            "{a",
            "{a b}",
            "{a{b}}",
            "{=a}",
            "{!a}",
            "{a:0}",
            "{a:10000}",
            "{a:x}",
            "{a,,b}",
            "{?}",
            "with space",
            "x{a}%zz",
            "{" + ",".join(f"v{n}" for n in range(40)) + "}",
        ):
            with self.subTest(text), self.assertRaises(TemplateError):
                Template(text).compile()


class Matching(unittest.TestCase):
    def check(self, text, address, expected):
        with self.subTest(text, address=address):
            self.assertEqual(Template(text).match(address), expected)

    def test_one_variable(self):
        self.check("notes://{name}", "notes://shopping", {"name": "shopping"})
        self.check("notes://{name}", "notes://a%20b%2Fc", {"name": "a b/c"})
        self.check("notes://{name}", "notes://%C3%BC", {"name": "ü"})
        self.check("notes://{name}", "NOTES://x", {"name": "x"})
        self.check("notes://{name}", "notes://", {})
        self.check("notes://{name}", "notes://a/b", None)
        self.check("notes://{name}", "other://a", None)
        self.check("notes://{name}", "notes://a?b=1", None)

    def test_paths(self):
        self.check("file:///home/{+path}", "file:///home/a/b%20c.txt", {"path": "a/b c.txt"})
        self.check("file:///home{/path*}", "file:///home/a/b", {"path": ["a", "b"]})
        self.check("x://{a}/{b}", "x://1/2", {"a": "1", "b": "2"})
        self.check("x://{a}/{b}", "x://1/2/3", None)
        self.check("x://{a}/{+b}", "x://1/2/3", {"a": "1", "b": "2/3"})
        self.check("x://{+a}/{b}", "x://1/2/3", {"a": "1/2", "b": "3"})
        self.check("x://{a}-{b}.txt", "x://1-2-3.txt", {"a": "1-2", "b": "3"})
        self.check("x://{a}{+b}", "x://1/2/3", {"a": "1", "b": "/2/3"})
        self.check("x://{a}{/b}", "x://1/2", {"a": "1", "b": "2"})
        self.check("x://{a}{/b}", "x://1", {"a": "1"})
        self.check("x://{a}{;v,w}", "x://1;v=2;w=3", {"a": "1", "v": "2", "w": "3"})
        self.check("x://{a};{b}", "x://1;2;3", {"a": "1;2", "b": "3"})

    def test_parameters_can_be_missing_and_in_any_order(self):
        text = "log://{day}{?level,limit}"
        self.check(text, "log://1", {"day": "1"})
        self.check(text, "log://1?limit=5", {"day": "1", "limit": "5"})
        self.check(text, "log://1?limit=5&level=a%26b", {"day": "1", "limit": "5", "level": "a&b"})
        self.check(text, "log://1?other=5", None)
        self.check("x://a{?t*}", "x://a?t=1&t=2", {"t": ["1", "2"]})
        self.check("x://a{?any*}", "x://a?b=1&c=2", {"any": {"b": "1", "c": "2"}})
        self.assertEqual(Template(text).optional, {"level", "limit"})

    def test_there_and_back(self):
        for text in ("n://{a}", "n://{a}/{b}{?c}", "n://x{/a,b}", "n://{+a}", "n://{a}{#b}"):
            template = Template(text)
            values = {name: f"ä {name}!" for name in template.names}
            with self.subTest(text):
                self.assertEqual(template.match(template.expand(values)), values)

    def test_the_more_exact_template_weighs_more(self):
        texts = ["{+all}", "x://{+path}", "x://{a}/{b}", "x://notes/{name}", "x://notes/{name}.md"]
        weights = [Template(text).weight for text in texts]
        self.assertEqual(weights, sorted(weights))
        self.assertEqual(len(set(weights)), len(weights))

    def test_templates_that_cannot_be_reversed(self):
        for text in (
            "{a}{b}",
            "x://{+a}{+b}",
            "x://{+a}{b}",
            "x://{a}{.b}",
            "x://{+a}{/b}",
            "x://{/a*}{/b}",
            "x://{a:3}/{a}",
            "x://{a}{?b}{?c}",
            "x://{a}{?b}/c",
        ):
            with self.subTest(text), self.assertRaises(TemplateError):
                Template(text).compile()

    def test_long_addresses_take_no_longer_than_they_should(self):
        template = Template("x:{+a}/{+b}/{+c}/{d}")
        started = time.perf_counter()
        template.match("x:" + "/" * 4000)
        template.match("x:" + "a/" * 2000 + "?")
        self.assertLess(time.perf_counter() - started, 1.0)


class Addresses(unittest.TestCase):
    def test_usual_form(self):
        for given, usual in {
            "NOTES://A%7eb": "notes://A~b",
            "notes://a%2fb": "notes://a%2Fb",
            "notes://a b": "notes://a%20b",
            "notes://ü": "notes://%C3%BC",
            "notes://100%": "notes://100%25",
            "notes://a%20b?x=1#y": "notes://a%20b?x=1#y",
        }.items():
            with self.subTest(given):
                self.assertEqual(uri.normalize(given), usual)
                self.assertEqual(uri.normalize(usual), usual)

    def test_files(self):
        for path in ("/", "/a b/ü#?%.txt", "/a&b=c;d", "/x\udcff"):
            with self.subTest(path):
                self.assertEqual(uri.to_path(uri.from_path(path)), path)
        self.assertEqual(uri.to_path("file://localhost/a"), "/a")
        self.assertEqual(uri.to_path("file:///a?start=1"), "/a")
        for other in ("file://server/a", "http://x/a", "/a", "file:relative"):
            with self.subTest(other):
                self.assertIsNone(uri.to_path(other))

    def test_parameters(self):
        self.assertEqual(uri.parameters("x://a?b=1&c=a%20b&d"), {"b": "1", "c": "a b", "d": ""})
        self.assertEqual(uri.parameters("x://a"), {})

    def test_format(self):
        check, _ = FORMATS["uri-template"]
        self.assertTrue(check("x://{a}{?b*}"))
        self.assertTrue(check("{a}{b}"))  # valid, although it cannot be reversed
        self.assertFalse(check("x://{a"))


if __name__ == "__main__":
    unittest.main()
