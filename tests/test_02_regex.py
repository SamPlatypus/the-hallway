"""Regular expressions for JSON Schema."""

from __future__ import annotations

import random
import re
import time
import unittest

from hallway.registry.regex import Pattern, PatternError, TooComplex, is_pattern

from .support import in_thread


class Matching(unittest.TestCase):
    def assertSearch(self, *cases):
        for pattern, text, expected in cases:
            with self.subTest(pattern=pattern, text=text):
                self.assertIs(Pattern(pattern).search(text), expected)

    def test_the_basics(self):
        self.assertSearch(
            ("", "", True),
            ("b", "abc", True),
            ("^b", "abc", False),
            ("c$", "abc", True),
            ("^$", "x", False),
            ("a{,3}", "a{,3}", True),
            ("^(ab|cd)+$", "abcdab", True),
            ("^(ab|cd)+$", "abcda", False),
            ("^a{2,3}$", "a", False),
            ("^a{2,3}$", "aaa", True),
            ("^a{2,3}$", "aaaa", False),
            ("^a{2}b{0}c{1,}$", "aacc", True),
            ("(?<year>[0-9]{4})", "in 2026", True),
            (r"\/x\-", "/x-", True),
        )

    def test_the_dialect_is_that_of_javascript(self):
        self.assertSearch(
            (r"^\d+$", "12\n", False),  # Python's $ allows a final newline
            (r"^\d$", "\u0663", False),
            (r"^\w$", "\u00e9", False),
            (r"^\s$", "\u00a0", True),
            ("^[^]$", "\n", True),
            ("[]", "a", False),
            ("^.$", "\r", False),
            (r"^\cA$", "\x01", True),
            (r"^[\w-.]+$", "a-b.c", True),
            ("^[[&&~]+$", "[&~", True),
            (r"\B", "", True),
        )

    def test_unicode(self):
        self.assertSearch(
            (r"^\p{L}+$", "\u00dcn\u00ef", True),
            (r"^\p{Lu}", "\u00fc", False),
            (r"^\P{L}+$", "123", True),
            (r"^[^\p{L}]+$", "1a", False),
            (r"^[\P{L}x]+$", "1x2", True),
            (r"^\p{Uppercase_Letter}$", "\u00dc", True),
            (r"^\u{1F600}$", "\U0001f600", True),
            (r"^\uD83D\uDE00$", "\U0001f600", True),
            ("^.$", "\U0001f600", True),
        )

    def test_look_ahead_and_word_edges(self):
        password = r"^(?=.*[A-Z])(?=.*\d).{4,}$"
        self.assertSearch(
            (password, "aB3x", True),
            (password, "ab3x", False),
            (password, "aBcx", False),
            (r"^(?!.*\.\.)[\w.]+$", "a.b", True),
            (r"^(?!.*\.\.)[\w.]+$", "a..b", False),
            ("(?!^a)b", "ab", True),  # may only match after the first character
            (r"\bfoo\b", "a foo b", True),
            (r"\bfoo\b", "afoo b", False),
        )

    def test_rounds_that_read_nothing(self):
        self.assertSearch(
            ("^(a?){3}$", "", True),
            ("^(a|b?){2,3}$", "aba", True),
            ("^(a|b?){2,3}$", "abab", False),
            ("^(?:^|a){3}$", "aa", True),
            ("^(?:^|a){3}$", "aaaa", False),
            ("^(a*)*$", "aaa", True),
        )

    def test_invalid_patterns_are_explained(self):
        cases = {
            "(": "not closed",
            ")": "nothing to close at position 0",
            "[a": "not closed",
            "a**": "nothing to repeat at position 2",
            "[b-a]": "reversed range",
            "a{3,1}": "reversed numbers",
            r"\q": r"unknown escape \q",
            r"\p{Greek}": "unknown general category Greek",
            r"end\Z": "use $",
            "(?i)yes": "write [Aa]",
            "(?P<x>a)": "without the P",
            "(" * 60 + ")" * 60: "too many nested groups",
        }
        for pattern, reason in cases.items():
            with self.subTest(pattern=pattern):
                with self.assertRaises(PatternError) as caught:
                    Pattern(pattern)
                self.assertIn(reason, str(caught.exception))
                self.assertFalse(is_pattern(pattern))

    def test_unsupported_patterns_are_still_valid_syntax(self):
        for pattern in (r"(a)\1", "(?<=a)b", r"(?<x>a)\k<x>"):
            with self.subTest(pattern=pattern):
                with self.assertRaisesRegex(PatternError, "not supported"):
                    Pattern(pattern)
                self.assertTrue(is_pattern(pattern))


class RunTime(unittest.TestCase):
    def test_patterns_that_make_python_hang(self):
        cases = (
            (r"^(\w+\s?)+$", "a" * 5000 + "!"),
            (r"(ab|\w)*x$", "ab" * 2500),
            ("^(a|a)*$", "a" * 5000 + "b"),
            ("(.*)(.*)(.*)(.*)=", "a" * 5000),
            ("^(a{0,16}){0,16}$", "a" * 300 + "b"),
        )
        for pattern, text in cases:
            with self.subTest(pattern=pattern):
                started = time.perf_counter()
                self.assertFalse(Pattern(pattern).search(text))
                self.assertLess(time.perf_counter() - started, 1.0)

    def test_giving_up(self):
        with self.assertRaises(TooComplex):
            Pattern("((a{1,50}){1,50}){1,50}b").search("a" * 3000)

    def test_memory_is_bounded(self):
        pattern = Pattern("^.{1,1000000}$")
        text = "".join(chr(33 + i % 3000) for i in range(30_000))
        self.assertTrue(pattern.search(text))
        self.assertLessEqual(pattern._remembered, 10_002)

    def test_several_threads(self):
        pattern = Pattern(r"^(?:[a-z]{1,5}\d?)+$")
        texts = ["abc1" * n + "!" * (n % 2) for n in range(200)]

        def run():
            return [pattern.search(text) for text in texts]

        expected = [bool(text) and not text.endswith("!") for text in texts]
        for result in [in_thread(run) for _ in range(4)]:
            self.assertEqual(result(), expected)


class ComparisonWithPython(unittest.TestCase):
    """Random patterns that mean the same in both dialects."""

    def pattern(self, rng, depth=0):
        choice = rng.random()
        if depth > 3 or choice < 0.35:
            return rng.choice(["a", "b", "c", "_", " ", "[ab]", "[^a]", ".", r"\w", r"\W"])

        def inner():
            return self.pattern(rng, depth + 1)

        if choice < 0.55:
            return inner() + inner()
        if choice < 0.68:
            return f"(?:{inner()}|{inner()})"
        if choice < 0.86:
            counts = ["*", "+", "?", "{2}", "{1,2}", "{2,3}", "{0,2}", "{2,}", "*?"]
            return f"(?:{inner()}){rng.choice(counts)}"
        if choice < 0.93:
            return rng.choice([r"\b", "^", "$"]) + inner()
        if choice < 0.97:
            return rng.choice(["(?=", "(?!", "(?!^", "(?=^"]) + f"{inner()}){inner()}"
        return f"(?:{inner()}|)"

    def test_same_answers(self):
        rng = random.Random(20260728)
        for _ in range(3000):
            pattern = self.pattern(rng)
            python = pattern.replace("$", r"\Z").replace(".", r"[^\n\r\u2028\u2029]")
            expected, own = re.compile(python, re.ASCII), Pattern(pattern)
            for _ in range(5):
                text = "".join(rng.choice("abc_ \n") for _ in range(rng.randrange(8)))
                if own.search(text) != bool(expected.search(text)):
                    self.fail(f"{pattern!r} on {text!r}")


if __name__ == "__main__":
    unittest.main()
