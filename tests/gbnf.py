"""Reads grammars in the notation of llama.cpp, to test them without a model."""

from __future__ import annotations

import functools
import re

_TOKENS = re.compile(
    r"""\s*(?:
        (?P<literal>"(?:[^"\\]|\\.)*")
      | (?P<set>\[(?:[^\]\\]|\\.)*\])
      | (?P<name>[a-zA-Z][a-zA-Z0-9-]*)
      | (?P<times>\{\d*,?\d*\}|[*+?])
      | (?P<sign>[()|])
    )""",
    re.VERBOSE,
)
_ESCAPED = re.compile(r"\\(?:x([0-9a-fA-F]{2})|u([0-9a-fA-F]{4})|(.))", re.DOTALL)


def _unescape(text):
    plain = {"n": "\n", "r": "\r", "t": "\t"}
    return _ESCAPED.sub(
        lambda found: (
            chr(int(found[1] or found[2], 16))
            if found[1] or found[2]
            else plain.get(found[3], found[3])
        ),
        text,
    )


class Grammar:
    def __init__(self, text):
        self.rules = {}
        for line in text.split("\n"):
            name, assigned, expression = line.partition(" ::= ")
            if not assigned or not re.fullmatch("[a-zA-Z0-9-]+", name) or name in self.rules:
                raise ValueError(f"not a rule: {line}")
            self._tokens = self._split(expression)
            self.rules[name] = self._alternatives()
            if self._tokens:
                raise ValueError(f"unexpected {self._tokens[0]} in {line}")
        for name in self._named:
            if name not in self.rules:
                raise ValueError(f"there is no rule {name}")

    _named = ()

    def _split(self, text):
        tokens, at = [], 0
        while text[at:].strip():
            found = _TOKENS.match(text, at)
            if found is None:
                raise ValueError(f"cannot read {text[at:]!r}")
            tokens.append((found.lastgroup, found[found.lastgroup]))
            at = found.end()
        return tokens

    def _alternatives(self):
        ways = [self._sequence()]
        while self._tokens and self._tokens[0] == ("sign", "|"):
            self._tokens.pop(0)
            ways.append(self._sequence())
        return "any", ways

    def _sequence(self):
        parts = []
        while self._tokens and self._tokens[0] not in (("sign", "|"), ("sign", ")")):
            kind, text = self._tokens.pop(0)
            if kind == "literal":
                part = "text", _unescape(text[1:-1])
            elif kind == "set":
                part = "set", re.compile(_as_set(text))
            elif kind == "name":
                self._named = (*self._named, text)
                part = "rule", text
            elif text == "(":
                part = self._alternatives()
                if self._tokens.pop(0) != ("sign", ")"):
                    raise ValueError("a bracket is not closed")
            else:
                raise ValueError(f"nothing to repeat before {text}")
            if self._tokens and self._tokens[0][0] == "times":
                times = self._tokens.pop(0)[1]
                least, most = {"*": (0, None), "+": (1, None), "?": (0, 1)}.get(times, (0, 0))
                if times.startswith("{"):
                    first, comma, second = times[1:-1].partition(",")
                    least = int(first or 0)
                    most = (int(second) if second else None) if comma else least
                part = "times", part, least, most
            parts.append(part)
        return "all", parts

    def accepts(self, text):
        """Whether the whole text is possible."""
        return len(text) in self._ends("root", text)

    def begins(self, text):
        """Whether a possible text can begin like this."""
        self._furthest = 0
        self._ends("root", text)
        return self._furthest >= len(text)

    def _ends(self, name, text):
        self._furthest = 0

        @functools.cache
        def rule(name, at):
            return frozenset(match(self.rules[name], at))

        def match(node, at):
            self._furthest = max(self._furthest, at)
            kind = node[0]
            if kind == "text":
                if text.startswith(node[1], at):
                    return {at + len(node[1])}
                if node[1].startswith(text[at:]):
                    self._furthest = len(text)
                return set()
            if kind == "set":
                return {at + 1} if at < len(text) and node[1].match(text[at]) else set()
            if kind == "rule":
                return rule(node[1], at)
            if kind == "any":
                return set().union(*(match(way, at) for way in node[1]))
            if kind == "all":
                ends = {at}
                for part in node[1]:
                    ends = set().union(*(match(part, end) for end in ends))
                return ends
            _, part, least, most = node
            found, ends, count = set() if least else {at}, {at}, 0
            while ends and (most is None or count < most):
                ends = set().union(*(match(part, end) for end in ends)) - found
                count += 1
                if count >= least:
                    found |= ends
            return found

        return rule(name, 0)


def _as_set(text):
    """The same set of characters for Python."""
    negated = text.startswith("[^")
    inside = _ESCAPED.sub(
        lambda found: re.escape(_unescape(found[0])), text[2 if negated else 1 : -1]
    )
    return f"[{'^' if negated else ''}{inside.replace('[', chr(92) + '[')}]"
