"""The language of prompts: expressions, statements, and the header of a file."""

from __future__ import annotations

import time
import unittest

from hallway.errors import NotFound, ToolError
from hallway.kit.content import Image
from hallway.kit.reply import Reply
from hallway.prompts import expressions, filters, header
from hallway.prompts.expressions import TemplateError
from hallway.prompts.template import MAX_CHARS, Expression, Template
from hallway.testing import FakeContext

TASKS = [
    {"name": "Shop", "size": 3, "tags": ["food", "town"]},
    {"name": "call", "size": 10, "done": True},
    {"name": "Bake", "size": None},
]
VALUES = {
    "a": 1,
    "b": "2",
    "name": "Ada",
    "none_yet": None,
    "yes": True,
    "tasks": TASKS,
    "about": {"city": "Ulm", "deep": {"er": [1, 2, 3]}},
    "text": "one\n\ntwo\nthree\n",
    "json": '{"x": [5, 6], "y": "z"}',
}


class TemplateCase(unittest.TestCase):
    def assertRenders(self, cases, **values):
        for text, expected in cases.items():
            with self.subTest(text):
                self.assertEqual(Template(text).render(**values), expected)

    def assertFails(self, cases, **values):
        for text, expected in cases.items():
            with self.subTest(text), self.assertRaises(TemplateError) as caught:
                Template(text, "t.md").render(**values)
            with self.subTest(text):
                self.assertIn(expected, str(caught.exception))


class Expressions(TemplateCase):
    def test_values(self):
        self.assertRenders(
            {
                "{{ name }}!": "Ada!",
                "{{name}}": "Ada",
                "{{ 'it\\'s' }} {{ \"a\\nb\\\\\" }}": "it's a\nb\\",
                "{{ 12 }} {{ 1.50 }} {{ -3 }} {{ --3 }}": "12 1.5 -3 3",
                "{{ true }} {{ False }} [{{ none }}]": "true false []",
                "[{{ none_yet }}]": "[]",
                "{{ 0.1 + 0.2 }} {{ 6 / 2 }}": "0.3 3",
                "{{ [1, 'x', [2]] }} {{ [] }}": '[1, "x", [2]] []',
                "{{ {'k': a, 1: 'ü',} }}": '{"k": 1, "1": "ü"}',
                "{{ about }}": '{"city": "Ulm", "deep": {"er": [1, 2, 3]}}',
                "{{ yes }}": "true",
            },
            **VALUES,
        )

    def test_looking_into_data(self):
        self.assertRenders(
            {
                "{{ about.city }} {{ about['city'] }} {{ about.deep.er[1] }}": "Ulm Ulm 2",
                "{{ about.deep.er.0 }} {{ about.deep.er[-1] }}": "1 3",
                "[{{ about.nothing }}] [{{ about.nothing.more }}] [{{ tasks[9].name }}]": (
                    "[] [] []"
                ),
                "{{ name[0] }}{{ tasks[1].name }} [{{ ''.b }}]": "Acall []",
                # A text that is JSON can be taken apart as well.
                "{{ json.x[0] }} {{ json.y }}": "5 z",
            },
            **VALUES,
        )

    def test_operators(self):
        self.assertRenders(
            {
                "{{ 1 + 2 * 3 - 4 / 8 }} {{ (1 + 2) * 3 }}": "6.5 9",
                "{{ 7 // 2 }} {{ 7 % 4 }} {{ -7 // 2 }} {{ - 2 * 3 }}": "3 3 -4 -6",
                "{{ b * 3 }} {{ b + 1 if b is number else b ~ 1 }}": "6 21",
                "{{ 'a' + 'b' }} {{ [1] + [2] }} {{ 'x' ~ 1 ~ none ~ 'y' }}": "ab [1, 2] x1y",
                "{{ 1 < 2 }} {{ 2 <= 1 }} {{ 'b' > 'a' }} {{ '10' > 9 }}": "true false true true",
                # A number may be a text, and nobody knows how large something missing is.
                "{{ '10' < '9' }} {{ '2026-01-02' < '2026-01-10' }}": "false true",
                "{{ none < 5 }} {{ 5 < none }} {{ '' > 1 }} {{ about.age <= 9 }}": (
                    "false false false false"
                ),
                "{{ '2' == 2 }} {{ '2' != 2 }} {{ none == '' }} {{ true == 'true' }}": (
                    "true false false true"
                ),
                "{{ 'd' in name }} {{ 2 in ['2'] }} {{ 5 not in [1] }} {{ 1 in none }}": (
                    "true true true false"
                ),
                "{{ 'city' in about }}": "true",
                "{{ 1 == 1 and 2 > 1 or false }} {{ not yes }} {{ not not yes }}": (
                    "true false true"
                ),
                "{{ none or 'x' }} {{ 'a' and 'b' }} {{ not a == 2 }}": "x b true",
                "{{ 'big' if a > 5 else 'small' }} [{{ 'x' if a > 5 }}]": "small []",
                "{{ 1 if false else 2 if false else 3 }}": "3",
            },
            **VALUES,
        )

    def test_tests(self):
        self.assertRenders(
            {
                "{{ name is defined }} {{ lost is defined }} {{ lost is not defined }}": (
                    "true false true"
                ),
                "{{ lost is undefined }} {{ none_yet is none }} {{ a is not none }}": (
                    "true true true"
                ),
                "{{ '' is empty }} {{ [] is empty }} {{ lost is empty }} {{ 0 is empty }}": (
                    "true true true false"
                ),
                "{{ b is string }} {{ a is number }} {{ yes is number }}": "true true false",
            },
            **VALUES,
        )

    def test_filters(self):
        self.assertRenders(
            {
                "{{ name|upper }} {{ name|lower }} {{ 'ab c'|title }} {{ 'aB'|capitalize }}": (
                    "ADA ada Ab C AB"
                ),
                "{{ ' x '|trim }}|{{ 'a-b'|replace('-', '+') }}|{{ 'a-b'|replace('-') }}": (
                    "x|a+b|ab"
                ),
                "{{ tasks|map('name')|join(', ') }} {{ [1, 2]|join }}": "Shop, call, Bake 12",
                "{{ tasks|sort('name')|map('name')|join(' ') }}": "Bake call Shop",
                # What is missing always comes last.
                "{{ tasks|sort('size', reverse=true)|map('name')|join(' ') }}": "call Shop Bake",
                "{{ ['10', '9', '', '-1.5']|sort }}": '["-1.5", "9", "10", ""]',
                "{{ ['b', none, 'a']|sort(reverse=true) }}": '["b", "a", null]',
                "{{ [3, 1, 2]|first(2) }} {{ [3, 1, 2]|last(2) }} {{ [3]|last(5) }}": (
                    "[3, 1] [1, 2] [3]"
                ),
                "{{ text|lines|last(1) }} {{ name|first(2) }}{{ name|last(0) }}": '["three"] Ad',
                "{{ [3, 1, 2]|sort }} {{ ['b', 'A']|sort }} {{ [1, 2]|reverse }}": (
                    '[1, 2, 3] ["A", "b"] [2, 1]'
                ),
                "{{ text|lines|length }} {{ text|length }} {{ tasks|count }}": "3 15 3",
                "{{ [1, 2]|first }} {{ [1, 2]|last }} {{ name|first }} [{{ []|first }}]": (
                    "1 2 A []"
                ),
                "{{ lost|default('x') }} {{ ''|default('y') }} {{ 0|default(5) }}": "x y 0",
                "{{ about.lost.er|default('-') }}": "-",
                "{{ '3.7'|int }} {{ '3'|float }} {{ 3.14159|round(2) }} {{ 2.5|round }}": (
                    "3 3 3.14 2"
                ),
                "{{ [1, '2', 3]|sum }} {{ [1, 1, 2]|unique }}": "6 [1, 2]",
                "{{ tasks|sum('size') }} {{ ['1.5', none, '']|sum }} {{ []|sum }}": "13 1.5 0",
                "{{ 'a b'|split }} {{ 'a,b'|split(',') }} {{ about|items|length }}": (
                    '["a", "b"] ["a", "b"] 2'
                ),
                "{{ 'a\\n\\nb'|quote }}": "> a\n>\n> b",
                "{{ 'a\\nb'|indent(2) }}": "a\n  b",  # the first line stands at the margin
                "{{ json|json|length }} {{ about.deep|tojson }}": '2 {"er": [1, 2, 3]}',
                "{{ 'a\\nb'|indent(2, first=true) }}": "  a\n  b",
                "{{ [1, 2]|list|length }} {{ 5|string is string }}": "2 true",
                "{{ [3, 1]|min }} {{ [3, none, 1]|max }} [{{ []|max }}]": "1 3 []",
                "{{ tasks|max(attribute='size') }}": '{"name": "call", "size": 10, "done": true}',
                # The way they are written in Jinja.
                "{{ tasks|map(attribute='name')|join('-') }}": "Shop-call-Bake",
                "{{ tasks|join(', ', attribute='name') }}": "Shop, call, Bake",
                "{{ tasks|sort(attribute='name')|first|tojson }}": '{"name": "Bake", "size": null}',
                "{{ ['a', 'b']|map('upper')|join }}": "AB",
                "{{ 0|default(5, true) }} {{ 0|default(5, boolean=true) }}": "5 5",
            },
            **VALUES,
        )

    def test_long_texts(self):
        text = "\n".join(f"line {number}" for number in range(100))
        limited = Template("{{ text|limit(120) }}").render(text=text)
        self.assertLess(len(limited), 200)
        self.assertRegex(limited, r"line \d+\n\[\d+ more characters were left out\.\]\Z")
        pieces = filters.parts(text, 200)
        self.assertTrue(all(len(piece) <= 200 for piece in pieces))
        self.assertEqual("\n".join(pieces), text)
        self.assertEqual(filters.parts("a" * 250, 100), ["a" * 100, "a" * 100, "a" * 50])
        self.assertEqual(filters.parts("  ", 100), [])
        by_paragraph = filters.parts("a" * 60 + "\n\n" + "b" * 60, 100)
        self.assertEqual(by_paragraph, ["a" * 60, "b" * 60])

    def test_mistakes(self):
        self.assertFails(
            {
                "{{ nam }}": "t.md, line 1: nam is missing. Did you mean name?",
                "\n\n{{ name|uper }}": "line 3: there is no filter uper. Did you mean upper?",
                "{{ name is definde }}": "there is no test definde. Did you mean defined?",
                "{{ exec('x') }}": "there is no function exec(). There are: call, now,",
                "{{ read }}": "read is a function, so write read(...)",
                "{{ name + 1 }}": "use ~ instead of +",
                "{{ name * 2 }}": "'Ada' is not a number",
                "{{ none * 2 }}": "a number is missing here. If that may happen, write |default(0)",
                "{{ name.first }}": "there is no first in this: 'Ada'",
                "{{ tasks.name }}": "write [0].name, and for all of them |map('name')",
                "{{ 1 / 0 }}": "nothing can be divided by zero",
                "{{ name|join(',') }}": "'Ada' is not a list. For the lines of a text, write |lines",
                "{{ 1 ~ 2 + 3 }}": "use ~ instead of +",  # as in Jinja, ~ comes first
                "{{ tasks|sort(1, 2, 3) }}": "sort takes",
                "{{ name|upper(1) }}": "upper takes",
                "{{ [1]|sort(by='x') }}": "sort got an unexpected keyword argument 'by'",
                "{{ name|json }}": "this is not JSON: 'Ada'",
                "{{ name name }}": "'name' is not expected there",
                "{{ 1 + }}": "something is missing at the end",
                "{{ (1 }}": "')' is expected instead of the end",
                "{{ [1 2] }}": "']' is expected instead of '2'",
                "{{ about. }}": "a name is expected behind the dot",
                "{{ 'a }}": "has no }}. For a text that contains {{, write {% raw %}",
                "{{ 1 ? 2 }}": "there is '?' in {{ 1 ? 2 }}",
                "{{ name|limit }}": "limit missing 1 required positional argument: 'size'",
                "{{ now(form='x', 'y') }}": "values with a name have to come last",
                "{{ }}": "something is missing at the end",
                "{{ 9999999999 * 9999999999 * 9999999999 * 9999999999 }}": "a number is too large",
                "{{ range(5000) }}": "range() goes up to 1000 numbers",
                "{{ __class__ }}": "__class__ is missing",
            },
            **VALUES,
        )

    def test_python_objects_are_out_of_reach(self):
        for text in (
            "{{ name.upper|default }}",
            "{{ name.__class__|default }}",
            "{{ about.__class__ }}",
            "{{ about.keys }}",
            "{{ tasks.append|default }}",
            "{{ ''['__class__'] }}",
        ):
            with self.subTest(text):
                self.assertEqual(Template(text).render(**VALUES), "")
        with self.assertRaises(TemplateError):
            Template("{{ name.__class__.__mro__() }}")
        with self.assertRaisesRegex(TemplateError, "cannot be read from this"):
            Template("{{ thing.x }}").render(thing=object())

    def test_now_and_range(self):
        year = str(time.localtime().tm_year)
        self.assertEqual(Template("{{ now('%Y') }}").render(), year)
        self.assertIn(year, Template("{{ now() }}").render())
        self.assertRenders({"{{ range(3) }} {{ range(1, 6, 2) }}": "[0, 1, 2] [1, 3, 5]"})

    def test_results_without_anything(self):
        """A query says in words that there is nothing, but that is not a result."""
        nothing = Reply("No rows. (Columns: a)", data=[])
        self.assertRenders(
            {
                "{% if rows %}yes{% else %}no{% endif %}": "no",
                "{{ rows or 'nothing' }} {{ rows and 'x' }}": "nothing No rows. (Columns: a)",
                "{{ 'some' if rows else 'none' }} {{ not rows }} {{ rows is empty }}": (
                    "none true true"
                ),
                "{{ rows|default('-', true) }} {{ rows|length }}": "- 0",
                "{% for a in [1, 2] if rows %}x{% else %}y{% endfor %}": "y",
                "{{ 'yes' if picture else 'no' }} {{ 'yes' if text else 'no' }}": "yes yes",
            },
            rows=nothing,
            picture=Reply("", data=b"\x89PNG"),
            text=Reply("x"),
        )


class Statements(TemplateCase):
    def test_conditions(self):
        text = "{% if a > 1 %}big{% elif a == 1 %}one{% else %}small{% endif %}"
        for value, expected in ((5, "big"), (1, "one"), (0, "small")):
            self.assertEqual(Template(text).render(a=value), expected)
        self.assertEqual(Template("x{% if a %}y{% endif %}").render(a=""), "x")

    def test_loops(self):
        self.assertRenders(
            {
                "{% for t in tasks %}{{ loop.index }}/{{ loop.length }} {{ t.name }}"
                "{% if not loop.last %}, {% endif %}{% endfor %}": "1/3 Shop, 2/3 call, 3/3 Bake",
                "{% for k, v in about.deep %}{{ k }}={{ v }}{% endfor %}": "er=[1, 2, 3]",
                "{% for i, j in [[1, 2], [3, 4]] %}{{ i * j }} {% endfor %}": "2 12",
                "{% for x in [] %}{{ x }}{% else %}nothing{% endfor %}": "nothing",
                "{% for x in none_yet %}{{ x }}{% endfor %}.": ".",
                "{% for x in lost %}{{ x }}{% else %}lost{% endfor %}": "lost",
                "{% for t in tasks if t.size %}{{ t.name }}{{ loop.index }}/{{ loop.length }} "
                "{% endfor %}": "Shop1/2 call2/2",
                "{% for t in tasks if t.lost %}{{ t.name }}{% else %}none{% endfor %}": "none",
                "{% for k, v in {'a': 1, 'b': 2} if v > a %}{{ k }}{% endfor %}": "b",
                "{% for x in json.x %}{{ x }}{% endfor %}": "56",
                "{% for line in text|lines %}- {{ line }}\n{% endfor %}": "- one\n- two\n- three",
                # The name means what it did before, once the loop is over.
                "{% for name in [1] %}{{ name }}{% endfor %}{{ name }}": "1Ada",
                "{% for a in [1, 2] %}{% for b in [3] %}{{ a }}{{ b }}{{ loop.index }} "
                "{% endfor %}{{ loop.index }};{% endfor %}": "131 1;231 2;",
            },
            **VALUES,
        )
        self.assertFails(
            {
                "{% for x in 'text' %}{% endfor %}": "'text' is not a list",
                "{% for a, b in [[1, 2, 3]] %}{% endfor %}": "2 names, but 3 values",
                "{% for x %}{% endfor %}": "'in' is expected instead of the end",
                "{% for 1 in x %}{% endfor %}": "a name is expected instead of '1'",
            }
        )

    def test_variables(self):
        self.assertRenders(
            {
                "{% set x = 3 %}{{ x * 2 }}": "6",
                "{% set x %}\n{{ name }}\nB\n{% endset %}[{{ x }}]": "[Ada\nB]",
                "{% set n = 0 %}{% for x in [1, 2] %}{% set n = n + x %}{% endfor %}{{ n }}": "3",
            },
            **VALUES,
        )

    def test_a_statement_leaves_no_line_behind(self):
        self.assertRenders(
            {
                "a\n{% if yes %}\nb\n{% endif %}\nc": "a\nb\nc",
                "a\n  {% if yes %}  \nb\n  {% endif %}\nc": "a\nb\nc",
                "a\r\n{% if yes %}\r\nb\r\n{% endif %}\r\nc": "a\r\nb\r\nc",
                "{% for x in [1, 2] %}\n- {{ x }}\n{% endfor %}\nend": "- 1\n- 2\nend",
                "a {% if yes %}b{% endif %} c": "a b c",
                "a\n{# a note #}\nb{# another #}": "a\nb",
                "a\n\n{# of two\nlines #}\n\nb": "a\n\n\nb",
                "a \n {%- if yes -%} \n b \n {%- endif %}": "ab",
                "a \n {{- name -}} \n b": "aAdab",
                # A line of which nothing is left disappears as well.
                "a\n{% if none_yet %}b{% endif %}\nc": "a\nc",
                "a\n{% if yes %}b{% endif %}\nc": "a\nb\nc",
                "a\n  {% if none_yet %}b{% endif %}  \nc": "a\nc",
                "a\n{% set x %}b{% endset %}\n{{ x }}\nc": "a\nb\nc",
                "a\n{% if none_yet %}b{% endif %}{% for x in [] %}{% endfor %}\nc": "a\nc",
                "a\n{% if none_yet %}b{% endif %}!\nc": "a\n!\nc",
                "a\n- {% if none_yet %}b{% endif %}\nc": "a\n- \nc",
                "a\n{{ name }}{% if none_yet %}b{% endif %}\nc": "a\nAda\nc",
                "{% for x in [1, 2, 3] %}\n{% if x != 2 %}- {{ x }}{% endif %}\n{% endfor %}\n"
                "end": "- 1\n- 3\nend",
                "{% if none_yet %}b{% endif %}\n\nc{% if yes %}{% endif %}": "c",
            },
            **VALUES,
        )

    def test_raw(self):
        self.assertRenders(
            {
                "{% raw %}{{ x }} {% if %}{% endraw %}!": "{{ x }} {% if %}!",
                "{%- raw -%}{{{% endraw %}": "{{",
                "{{ '{{' }} {{ '}}' }}": "{{ }}",
                "a { b } %} #} }}": "a { b } %} #} }}",
            }
        )

    def test_mistakes(self):
        self.assertFails(
            {
                "\n{% if a %}\nx": "t.md, line 2: {% if %} has no {% endif %}",
                "{% for a in b %}{% endif %}": "{% endif %} without {% if %}",
                "{% endfor %}": "{% endfor %} without {% for %}",
                "{% else %}": "{% else %} without {% if %}",
                "{% fro a in b %}": "there is no statement 'fro'. Did you mean for?",
                "{% %}": "a statement such as {% if ... %} is expected",
                "{% if a %}{% else x %}{% endif %}": "'x' is not expected there",
                "{% set 5 = 1 %}": "the name of a variable is expected instead of '5'",
                "{% set if = 1 %}": "the name of a variable is expected instead of 'if'",
                "{% include persona %}": "the name of a prompt is expected, in quotation marks",
                "{% if a": "has no %}",
                "{# a": "{# has no #}",
                "{% raw %}x": "{% raw %} has no {% endraw %}",
                "{% step x size=1 %}{% endstep %}": "a step has no option size",
                "{{ name }}\n{{ x\n}}\n{{ y|nothing }}": "line 4: there is no filter nothing",
            },
            **VALUES,
        )

    def test_limits(self):
        many = "{% for a in range(1000) %}{% for b in range(1000) %}{% endfor %}{% endfor %}"
        doubled = "{% set x = 'ab' %}{% for i in range(99) %}{% set x = x ~ x %}{% endfor %}"
        self.assertFails(
            {
                many: f"the loops have more than {expressions.MAX_ROUNDS} rounds",
                doubled: "a text or a list is too long",
                "{% set x = 'aa' %}{% for i in range(99) %}{% set x = x|replace('a', 'aaa') %}"
                "{% endfor %}": "a text or a list is too long",
                "{% if 1 %}" * 50 + "{% endif %}" * 50: "this is nested too deeply",
                "{{ " + "(" * 50 + "1" + ")" * 50 + " }}": "this is nested too deeply",
                "x" * (MAX_CHARS + 1): f"this has more than {MAX_CHARS} characters",
            }
        )

    def test_no_text_takes_long(self):
        for text in ("{{ '" * 5000, "{% if a %}" * 5000, "{" * 100_000, "{{ (" * 5000):
            started = time.monotonic()
            with self.assertRaises(TemplateError):
                Template(text).render()
            self.assertLess(time.monotonic() - started, 1.0)

    test_no_text_takes_long.__doc__ = "Not even one that is wrong."


class Needs(unittest.TestCase):
    """Which arguments a prompt has, and which of them somebody has to give."""

    def test_needs(self):
        for text, expected in {
            "{{ a }}{{ b|default('x') }}": {"a": True, "b": False},
            "{% if a %}{{ a }}{% endif %}": {"a": False},
            "{% if a %}{{ b }}{% endif %}": {"a": False, "b": True},
            "{{ a }}{% if a %}{% endif %}": {"a": True},
            "{{ a or b }}": {"a": False, "b": True},
            "{{ a and a.b }}": {"a": False},
            "{{ a if a else 'x' }}{{ b if c }}": {"a": False, "b": True, "c": False},
            "{{ a is defined }}{{ b is empty }}": {"a": False, "b": False},
            "{% for x in a %}{{ x }}{{ loop.index }}{% endfor %}": {"a": True},
            "{% for x in a %}{% else %}none{% endfor %}": {"a": False},
            "{% for x in a if x.y and b %}{{ x }}{% endfor %}": {"a": True, "b": False},
            "{% set x = a %}{{ x }}": {"a": True},
            "{% set x %}{{ b }}{% endset %}{{ x }}": {"b": True},
            "{% if a is defined %}{% if b %}{{ a }}{{ b }}{% endif %}{% endif %}": {
                "a": False,
                "b": False,
            },
            "{% if not a %}x{% elif b %}{{ a }}{% endif %}": {"a": False, "b": False},
            "{{ read('x').y }}{{ call('t', day=a) }}": {"a": True},
            "{% step x %}{{ a }}{% endstep %}{{ x }}": {"a": True},
        }.items():
            with self.subTest(text):
                self.assertEqual(Template(text).needs(), expected)

    def test_what_is_not_needed_may_be_left_out(self):
        text = "Hi{% if name %} {{ name }}{% endif %}{{ sign|default('!') }}"
        self.assertEqual(Template(text).render(), "Hi!")
        self.assertEqual(Template(text).render(name="Ada", sign="."), "Hi Ada.")

    def test_where_it_says_so(self):
        template = Template("\n{{ a }}\n{% if b %}{% endif %}")
        self.assertEqual(
            [(use.name, use.line, use.is_guarded) for use in template.uses],
            [("a", 2, False), ("b", 3, True)],
        )

    def test_what_it_uses(self):
        text = "{{ read('a://b') }}\n{{ call(name) }}{% attach 'c://d' %}{% include 'e' %}"
        template = Template(text + "{% step one %}{{ prompt('f') }}{% endstep %}")
        self.assertEqual(
            template.calls,
            [
                ("read", "a://b", 1),
                ("call", None, 2),
                ("read", "c://d", 2),
                ("prompt", "e", 2),
                ("prompt", "f", 2),
            ],
        )
        self.assertEqual(template.steps, ["one"])


class Parts(unittest.TestCase):
    """What ``{% include %}`` puts in the place of itself."""

    def setUp(self):
        self.texts = {
            "persona": "You are {{ tone|default('kind') }}.",
            "greet": "{% set word = 'Hello' %}{{ word }} {{ name }}!",
            "loop": "{% include 'loop' %}",
        }

    def part(self, name):
        text = self.texts.get(name)
        return None if text is None else Template(text, f"_{name}.md", part=self.part)

    def test_shares_the_variables(self):
        template = Template("{% include 'greet' %} {{ word }} again.", part=self.part)
        self.assertEqual(template.needs(), {"name": True})
        self.assertEqual(template.render(name="Ada"), "Hello Ada! Hello again.")

    def test_can_be_given_more(self):
        text = "{% include 'persona' tone='strict' %} {% include 'persona' %}"
        template = Template(text, part=self.part)
        self.assertEqual(template.needs(), {"tone": False})
        self.assertEqual(template.render(), "You are strict. You are kind.")
        self.assertEqual(template.render(tone="x"), "You are strict. You are x.")

    def test_what_is_tested_around_it_is_not_needed(self):
        text = "{% if name %}{% include 'greet' %}{% endif %}"
        self.assertEqual(Template(text, part=self.part).needs(), {"name": False})

    def test_errors_say_where(self):
        self.texts["bad"] = "\n{{ x|nothing }}"
        with self.assertRaisesRegex(TemplateError, r"_bad\.md, line 2: there is no filter"):
            Template("{% include 'bad' %}", "t.md", part=self.part)
        self.texts["wrong"] = "\n\n{{ x + 1 }}"
        template = Template("{% include 'wrong' %}", "t.md", part=self.part)
        with self.assertRaisesRegex(TemplateError, r"_wrong\.md, line 3: a text and a number"):
            template.render(x="a")


class Messages(unittest.TestCase):
    """Who says what, and what is attached."""

    def fill(self, text, *, limit=None, ctx=None, **values):
        messages = Template(text).fill(values, ctx, limit=limit)
        return [
            (message["role"], message["content"].get("text", message["content"]["type"]))
            for message in messages
        ]

    def test_speakers(self):
        text = "Hi\n{% assistant %}\nHello!\n\n{% user %}\nHow are {{ who }}?\n"
        self.assertEqual(
            self.fill(text, who="you"),
            [("user", "Hi"), ("assistant", "Hello!"), ("user", "How are you?")],
        )

    def test_one_message_after_the_other_of_the_same_speaker(self):
        self.assertEqual(self.fill("a{% user %}b\n{% user %}\n\nc"), [("user", "a\n\nb\n\nc")])
        self.assertEqual(self.fill("{% user %}{% assistant %} \n{% user %}x"), [("user", "x")])
        self.assertEqual(self.fill("\n  \n"), [])
        self.assertEqual(self.fill("\n\n  indented\n"), [("user", "  indented")])

    def test_attachments(self):
        offers = {"pic://cat": Image(b"\x89PNG"), "notes://a": "Buy milk"}
        ctx = FakeContext(offers=offers)
        text = "Look:\n{% attach 'pic://cat' %}\nWhat is it?"
        self.assertEqual(
            self.fill(text, ctx=ctx),
            [("user", "Look:"), ("user", "image"), ("user", "What is it?")],
        )
        filled = Template("{% attach where %}").fill({"where": "notes://a"}, ctx)
        self.assertEqual(filled[0]["content"]["resource"]["text"], "Buy milk")
        text = "{% set cat = read('pic://cat') %}{% attach cat %}"
        self.assertEqual(self.fill(text, ctx=ctx), [("user", "image")])
        with self.assertRaisesRegex(TemplateError, "of the type image; use {% attach"):
            self.fill("{{ read('pic://cat') }}", ctx=ctx)
        self.assertEqual(len(ctx.used), 4)

    def test_other_prompts(self):
        ctx = FakeContext(
            offers={
                "chat": [
                    {"role": "user", "content": "Is it {{ raining }}?"},
                    {"role": "assistant", "content": "No."},
                ],
                "say": lambda word: f"Say {word}.",
            }
        )
        self.assertEqual(
            self.fill("Before\n{% include 'chat' %}\nAfter", ctx=ctx),
            [
                ("user", "Before\n\nIs it {{ raining }}?"),
                ("assistant", "No."),
                ("user", "After"),
            ],
        )
        self.assertEqual(self.fill("{% include 'say' word=1+1 %}", ctx=ctx), [("user", "Say 2.")])
        self.assertEqual(
            self.fill("1. {{ prompt('say', word='a') }} 2.", ctx=ctx), [("user", "1. Say a. 2.")]
        )

    def test_tools_and_resources(self):
        ctx = FakeContext(
            offers={
                "tasks": lambda day: [{"name": f"Shop on {day}"}, {"name": "Bake"}],
                "device://battery": {"percent": 80},
                "broken": lambda: (_ for _ in ()).throw(ToolError("The lamp is off.")),
            }
        )
        text = (
            "{% for task in call('tasks', day=day) %}- {{ task.name }}\n{% endfor %}"
            "{{ read('device://battery').percent }} % {{ read('device://battery').percent }}"
        )
        self.assertEqual(
            self.fill(text, ctx=ctx, day="Monday"), [("user", "- Shop on Monday\n- Bake\n80 % 80")]
        )
        # What was fetched once is not fetched again.
        self.assertEqual(ctx.used, [("tasks", {"day": "Monday"}), ("device://battery", {})])
        with self.assertRaisesRegex(TemplateError, r"line 2: The lamp is off\."):
            self.fill("\n{{ call('broken') }}", ctx=ctx)
        with self.assertRaisesRegex(TemplateError, "there is no lost"):
            self.fill("{{ read('lost') }}", ctx=ctx)
        text = "{{ call('broken')|default('-') }}{{ read('lost') is defined }}"
        self.assertEqual(self.fill(text, ctx=ctx), [("user", "-false")])
        with self.assertRaisesRegex(TemplateError, "only possible in a prompt of a server"):
            Template("{{ read('x') }}").render()

    def test_a_long_table_loses_its_end(self):
        """Not a piece of every cell, which would leave nothing that can be read."""
        text = "{% for r in rows %}{{ r.id }}: {{ r.name }}\n{% endfor %}\nHow many are there?"
        rows = [{"id": number, "name": "x" * 20} for number in range(500)]
        [message] = Template(text).fill({"rows": rows}, limit=2000)
        lines = message["content"]["text"].split("\n")
        self.assertLessEqual(len(message["content"]["text"]), 2000)
        self.assertEqual(lines[:2], ["0: " + "x" * 20, "1: " + "x" * 20])
        self.assertRegex(lines[-2], r"\A\[\d+ more characters were left out\.\]\Z")
        self.assertRegex(lines[-3], r"\A\d\d: x{20}\Z")
        self.assertEqual(lines[-1], "How many are there?")
        # But if there are only a few long texts, each of them is shortened.
        text = "{% for n in notes %}{{ n }}\n{% endfor %}"
        [message] = Template(text).fill({"notes": ["a" * 900, "b" * 40, "c" * 900]}, limit=1000)
        found = message["content"]["text"]
        self.assertLessEqual(len(found), 1000)
        self.assertRegex(found, r"\Aa{400,}\n\[\d+ .*\]\nb{40}\nc{400,}\n\[\d+ .*\]\Z")
        # Loops in loops, with several people who speak.
        text = (
            "{% for r in rows %}{% user %}{% for i in [1, 2] %}{{ r.id }}{% endfor %} "
            "{% assistant %}{{ r.name }}{% endfor %}{% user %}Go on."
        )
        messages = Template(text).fill({"rows": rows}, limit=30_000)
        self.assertEqual(len(messages), 1001)
        self.assertEqual(messages[3]["content"]["text"], "x" * 20)
        self.assertEqual(messages[-1]["content"]["text"], "Go on.")
        messages = Template(text).fill({"rows": rows[:100]}, limit=1000)
        self.assertEqual(messages[-1]["content"]["text"], "Go on.")

    def test_what_is_put_in_is_shortened_but_not_the_template(self):
        text = "Read this: {{ long }} and this: {{ short }}. " + "x" * 100
        [(_, filled)] = self.fill(text, limit=600, long="word " * 1000, short="abc")
        self.assertLessEqual(len(filled), 600)
        self.assertGreater(len(filled), 450)
        self.assertIn("more characters were left out.]", filled)
        self.assertIn("and this: abc. xxx", filled)
        # Several long texts share the room equally.
        [(_, filled)] = self.fill("{{ a }}|{{ b }}", limit=1000, a="a" * 5000, b="b" * 5000)
        self.assertLessEqual(len(filled), 1000)
        self.assertAlmostEqual(filled.count("a"), filled.count("b"), delta=30)
        # Nothing happens to a template that is too long by itself.
        self.assertEqual(self.fill("x" * 50, limit=10), [("user", "x" * 50)])

    def test_replies(self):
        reply = Reply('{"a": [1]}')
        self.assertEqual(reply.data, {"a": [1]})
        self.assertIsNone(Reply("[no JSON").data)
        self.assertIsNone(Reply("plain").data)
        self.assertEqual(Reply("x", data=5).data, 5)
        self.assertEqual(Reply("a b").split(), ["a", "b"])


class SingleValues(unittest.TestCase):
    """``choices: {{ ... }}`` in the header of a prompt."""

    def test_value(self):
        ctx = FakeContext(offers={"files": {"files": ["a", "b"]}})
        for text in ("{{ call('files').files }}", "call('files').files"):
            self.assertEqual(Expression(text)({}, ctx), ["a", "b"])
        expression = Expression("{{ call('files', folder=folder ~ '/' ~ sub) }}")
        self.assertEqual(expression.names, {"folder", "sub"})
        with self.assertRaises(TemplateError):
            Expression("{{ a b }}")


class Header(unittest.TestCase):
    def split(self, text):
        return header.split(text)

    def test_no_header(self):
        self.assertEqual(self.split("Hello\n---\nx"), ({}, "Hello\n---\nx", 1))
        self.assertEqual(self.split("\ufeffHello"), ({}, "Hello", 1))
        self.assertEqual(self.split("---\n---\nHello"), ({}, "Hello", 3))
        self.assertEqual(self.split("---\n# nothing\n---"), ({}, "", 4))

    def test_everything(self):
        found, text, line = self.split(
            "---\n"
            "# A comment\n"
            "title: Plan my day   # another one\n"
            'description: "With \\"quotes\\": and # signs"\n'
            "url: http://127.0.0.1:8080/x#y\n"
            "\n"
            "arguments:\n"
            "  day: Which day\n"
            "  empty:\n"
            "  tone:\n"
            "    description: 'How it''s'  # said\n"
            "    choices: [friendly, \"very, strict\", 'x',]\n"
            "    other:\n"
            "      - one\n"
            "      - 'two'\n"
            "  file:\n"
            '    choices: {{ call("list", a={"b": 1}).files }}\n'
            "long: |\n"
            "  First\n"
            "    indented\n"
            "\n"
            "  last\n"
            "folded: >\n"
            "  one\n"
            "  two\n"
            "---\n"
            "\nText: {{ x }}\n"
        )
        self.assertEqual(
            found,
            {
                "title": "Plan my day",
                "description": 'With "quotes": and # signs',
                "url": "http://127.0.0.1:8080/x#y",
                "arguments": {
                    "day": "Which day",
                    "empty": None,
                    "tone": {
                        "description": "How it's",
                        "choices": ["friendly", "very, strict", "x"],
                        "other": ["one", "two"],
                    },
                    "file": {"choices": '{{ call("list", a={"b": 1}).files }}'},
                },
                "long": "First\n  indented\n\nlast",
                "folded": "one two",
            },
        )
        self.assertEqual((text, line), ("\nText: {{ x }}\n", 27))

    def test_short_forms(self):
        found, _, _ = self.split(
            "---\n"
            'a: {b: c, \'d e\': [1, {f: g}], "h": "i, }", url: http://x/y, k:, }  # yes\n'
            "empty: []\n"
            "none: {}\n"
            "list:\n"
            "  - name: day\n"
            "    description: Which day\n"
            "    choices:\n"
            "      - Monday\n"
            "      - http://x\n"
            "  -   name: tone\n"
            "      required: no\n"
            "  - {name: x}\n"
            "below:\n"
            "- one\n"
            "- two\n"
            "'quoted name': \"it's\"\n"
            "said: 'Hello' is a word  # really\n"
            "---\n"
        )
        self.assertEqual(
            found,
            {
                "a": {
                    "b": "c",
                    "d e": ["1", {"f": "g"}],
                    "h": "i, }",
                    "url": "http://x/y",
                    "k": None,
                },
                "empty": [],
                "none": {},
                "list": [
                    {
                        "name": "day",
                        "description": "Which day",
                        "choices": ["Monday", "http://x"],
                    },
                    {"name": "tone", "required": "no"},
                    {"name": "x"},
                ],
                "below": ["one", "two"],
                "quoted name": "it's",
                "said": "'Hello' is a word",
            },
        )

    def test_line_ends_of_windows(self):
        found, text, line = self.split("---\r\ntitle: x\r\n---\r\nHello\r\n")
        self.assertEqual((found, text, line), ({"title": "x"}, "Hello\r\n", 4))

    def test_mistakes(self):
        for text, expected in {
            "---\ntitle: x\n": "line 1: the header has no end; a line with --- is missing",
            "---\ntitle\n---\n": "line 2: 'title' should look like this: name: value",
            "---\na: 1\n\tb: 2\n---\n": "line 3: use spaces instead of tabs",
            "---\na: 1\n  b: 2\n---\n": "line 3: the space at the beginning of this line",
            "---\na:\n    b: 1\n  c: 2\n---\n": "line 4: the space at the beginning of this line",
            "---\na: 1\na: 2\n---\n": "line 3: a is there twice",
            "---\na: [1, 2\n---\n": "line 2: a list needs a ] at the end",
            '---\na: ["x\n---\n': "line 2: a quotation mark is missing",
            "---\na: ['x, y]\n---\n": "line 2: a quotation mark is missing",
            "---\na: [x 'y']}\n---\n": "line 2: '}' is not expected there. If it is a text",
            "---\na: ['x' y]\n---\n": "line 2: 'y]' is not expected in a list",
            "---\na: [draft] My title\n---\n": "line 2: 'My title' is not expected there. If",
            "---\na: [, x]\n---\n": "line 2: ', x]' is not expected there",
            "---\na: {x}\n---\n": "line 2: inside of { } it should look like this: name: v",
            "---\na: {x: y\n---\n": "line 2: this needs a } at the end of the same line",
            "---\na: {x: {y: z}\n---\n": "line 2: this needs a } at the end",
            "---\na:\n- b: 1\n   c: 2\n---\n": "line 4: the space at the beginning",
            '---\na: "x\n---\n': "line 2: a quotation mark is missing",
            "---\n- a\nb: 1\n---\n": "line 2: '- a' should look like this",
            "---\na:\n - x\n b: 1\n---\n": "line 4: the space at the beginning",
        }.items():
            with self.subTest(text), self.assertRaises(TemplateError) as caught:
                self.split(text)
            with self.subTest(text):
                self.assertIn(expected, str(caught.exception))


class Failures(unittest.TestCase):
    def test_what_is_known_about_an_error(self):
        error = TemplateError("wrong", 3, "a.md")
        self.assertEqual(str(error), "a.md, line 3: wrong")
        self.assertIsInstance(error, ToolError)
        self.assertEqual(str(TemplateError("wrong")), "wrong")

    def test_nothing_there_is_no_mistake_of_the_template(self):
        ctx = FakeContext(offers={"x": lambda: (_ for _ in ()).throw(NotFound("gone"))})
        self.assertEqual(Template("{{ read('x') or 'no' }}").needs(), {})
        with self.assertRaisesRegex(TemplateError, "gone"):
            Template("{{ read('x') or 'no' }}").fill({}, ctx)


if __name__ == "__main__":
    unittest.main()
