"""Grammars for llama.cpp, with which a small model can only write calls that work.

A model of a few billion parameters often has the right idea and the wrong
brackets. llama.cpp can hold it to a grammar while it writes: words that would
break the form are left out, and the model picks the best of the others. So
there is no JSON to repair, no unknown tool and no unknown argument.

The notation is called GBNF. :class:`Rules` writes it from the JSON schemas of
the tools. llama.cpp could do that itself, but every version does it a little
differently, and none lets text and a call follow each other.
"""

from __future__ import annotations

import json
import re

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Mapping
    from typing import Any

    Schema = dict[str, Any]

#: Rules that others refer to. They are written down only if they are needed.
#: The numbers of digits are limited, because models tend to get stuck in 0.3333.
_COMMON = {
    "char": r'[^"\\\x7F\x00-\x1F] | "\\" (["\\/bfnrt] | "u" [0-9a-fA-F]{4})',
    "string": r'"\"" char* "\""',
    "integer": r'"-"? ("0" | [1-9] [0-9]{0,15})',
    "number": r'integer ("." [0-9]{1,15})? ([eE] [-+]? [0-9]{1,3})?',
    "boolean": r'"true" | "false"',
    "null": r'"null"',
    "array": r'"[" (value (", " value)*)? "]"',
    "object": r'"{" (string ": " value (", " string ": " value)*)? "}"',
    "value": "string | number | boolean | null | array | object",
    "date": r'[0-9]{4} "-" [01] [0-9] "-" [0-3] [0-9]',
    "time": r'[0-2] [0-9] ":" [0-5] [0-9] (":" [0-5] [0-9])?',
    "zone": r'"Z" | [-+] [0-2] [0-9] ":" [0-5] [0-9]',
}
#: The forms of texts that are worth knowing. Everything else is up to the tool.
_FORMATS = {
    "date": r'"\"" date "\""',
    "time": r'"\"" time zone? "\""',
    "date-time": r'"\"" date "T" time zone? "\""',
}
_TYPES = ("string", "integer", "number", "boolean", "null", "array", "object")
#: Between two elements.
_SEPARATOR = ' ", " '
_BLANK = " \t\r\n"
_MAX_DEPTH = 12
_WORDS = re.compile(r"[a-z][a-z0-9-]*")
_QUOTED = re.compile(r'"(?:[^"\\]|\\.)*"|\[(?:[^\]\\]|\\.)*\]')


def literal(text: str) -> str:
    """A rule for exactly this text."""
    return f'"{"".join(_escape(sign, chr(34)) for sign in text)}"'


def _escape(sign: str, special: str) -> str:
    if sign in special or sign == "\\":
        return "\\" + sign
    if sign == "\n":
        return "\\n"
    if ord(sign) < 0x20 or ord(sign) == 0x7F:
        return f"\\x{ord(sign):02X}"
    return sign


def _exactly(value: Any) -> str:
    """A rule for exactly this value as JSON."""
    return literal(json.dumps(value, ensure_ascii=False))


class Rules:
    """The rules of one grammar.

    Its methods return expressions, which may refer to rules that they have
    added. :meth:`write` puts everything together.
    """

    def __init__(self) -> None:
        self._rules: dict[str, str] = {}
        self._references: dict[str, str] = {}

    def add(self, name: str, expression: str) -> str:
        """Add a rule. Returns its name, which may have got a number."""
        name = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
        name = name if name[:1].isalpha() else f"rule-{name}".rstrip("-")
        found, number = name, 1
        while found in self._rules or found in _COMMON or found == "root":
            number += 1
            found = f"{name}-{number}"
        self._rules[found] = expression
        return found

    def write(self, root: str) -> str:
        """The whole grammar, for which ``root`` is the rule to begin with."""
        lines = [f"root ::= {root}", *(f"{name} ::= {text}" for name, text in self._rules.items())]
        needed: dict[str, None] = {}
        pending = lines[:]
        while pending:
            for word in _WORDS.findall(_QUOTED.sub("", pending.pop())):
                if word in _COMMON and word not in needed:
                    needed[word] = None
                    pending.append(_COMMON[word])
        return "\n".join([*lines, *(f"{name} ::= {_COMMON[name]}" for name in needed)])

    # -- JSON -------------------------------------------------------------

    def value(self, schema: Any, name: str = "value") -> str:
        """An expression for the JSON values that match ``schema``, more or less.

        It covers what the parameters of tools usually look like. Where a schema
        demands more, such as a pattern or a smallest number, the tool itself
        will tell the model.
        """
        return self._value(schema, schema, name, 0)

    def _value(self, schema: Any, root: Any, name: str, depth: int) -> str:
        if not isinstance(schema, dict) or depth > _MAX_DEPTH:
            return "value"
        if isinstance(schema.get("$ref"), str):
            return self._reference(schema["$ref"], root, depth)
        if "const" in schema:
            return _exactly(schema["const"])
        if isinstance(schema.get("enum"), list) and schema["enum"]:
            return f"({' | '.join(_exactly(value) for value in schema['enum'])})"
        for word in ("anyOf", "oneOf"):
            if isinstance(schema.get(word), list) and schema[word]:
                choices = [self._value(choice, root, name, depth + 1) for choice in schema[word]]
                return f"({' | '.join(dict.fromkeys(choices))})"
        types = schema.get("type")
        if isinstance(types, list):
            choices = [self._typed(kind, schema, root, name, depth) for kind in types]
            return f"({' | '.join(dict.fromkeys(choices))})" if choices else "value"
        if types is None and isinstance(schema.get("properties"), dict):
            types = "object"
        return self._typed(types, schema, root, name, depth)

    def _typed(self, kind: Any, schema: Schema, root: Any, name: str, depth: int) -> str:
        if kind == "string":
            form = schema.get("format")
            return _FORMATS.get(form, "string") if isinstance(form, str) else "string"
        if kind == "object":
            return self._object(schema, root, name, depth)
        if kind == "array":
            items = schema.get("items")
            if not isinstance(items, dict):
                return "array"
            item = self._value(items, root, name, depth + 1)
            least = schema.get("minItems")
            some = f'{item} (", " {item})*'
            return f'"[" {some} "]"' if least else f'"[" ({some})? "]"'
        return kind if kind in _TYPES else "value"

    def _reference(self, address: str, root: Any, depth: int) -> str:
        """A definition in the same schema. It may contain itself."""
        known = self._references.get(address)
        if known is not None:
            return known
        target = root
        for step in address.removeprefix("#").strip("/").split("/"):
            key = step.replace("~1", "/").replace("~0", "~")
            target = target.get(key) if isinstance(target, dict) else None
        if not address.startswith("#/") or target is None:
            return "value"
        name = self.add(address.rpartition("/")[2], "")
        self._references[address] = name
        self._rules[name] = self._value(target, root, name, depth + 1)
        return name

    def _object(self, schema: Schema, root: Any, name: str, depth: int) -> str:
        """First what is required, then what is not, always in the same order."""
        properties = schema.get("properties")
        if not isinstance(properties, dict) or not properties:
            others = schema.get("additionalProperties")
            if others is False or (properties is not None and others is None):
                return '"{}"'
            if isinstance(others, dict):
                pair = f'string ": " {self._value(others, root, name, depth + 1)}'
                return f'"{{" ({pair} (", " {pair})*)? "}}"'
            return "object"
        required = schema.get("required")
        required = required if isinstance(required, list) else []
        pairs = {
            key: f"{literal(json.dumps(key, ensure_ascii=False) + ': ')} "
            + self._value(value, root, f"{name}-{key}", depth + 1)
            for key, value in properties.items()
        }
        first = [pairs[key] for key in pairs if key in required]
        rest = [pairs[key] for key in pairs if key not in required]
        # What may follow is a rule of its own for each step. Written into one
        # line, all combinations of optional ones would make it very long.
        following = ""
        starts = []
        for pair in reversed(rest):
            starts.append(f"{pair} {following}".rstrip())
            following = self.add(f"{name}-more", f'(", " {pair})? {following}'.rstrip())
        if first:
            inside = f"{_SEPARATOR.join(first)} {following}".rstrip()
        else:
            inside = f"({' | '.join(reversed(starts))})?"
        return f'"{{" {inside} "}}"'

    # -- text -------------------------------------------------------------

    def text(self, markers: Mapping[str, str | None], *, never: str = "") -> str:
        """An expression for any text up to one of the ``markers``, or without them.

        After a marker comes the expression that belongs to it. If that is
        ``None``, the marker cannot be written at all. The text begins neither
        with white space nor with one of the characters in ``never``, and it is
        not empty unless it begins with a marker: small models like to say
        nothing after they have used a tool.

        There is one rule for each beginning of a marker that may have been
        written so far. This way there is never more than one possibility to
        keep track of, which would cost time with every word.
        """
        begun = dict.fromkeys(marker[:size] for marker in markers for size in range(len(marker)))
        names = {written: self.add(f"text-{index}", "") for index, written in enumerate(begun)}
        for written, name in names.items():
            self._rules[name] = "| " + self._step(markers, written, names, "")
        return f"({self._step(markers, '', names, _BLANK + never)})"

    def _step(
        self, markers: Mapping[str, str | None], written: str, names: dict[str, str], never: str
    ) -> str:
        """What can follow after this beginning of a marker."""
        ways = []
        special = never
        for sign in dict.fromkeys("".join(markers)):
            after = written + sign
            # The longest beginning of a marker with which the text now ends.
            while after not in names and after not in markers:
                after = after[1:]
            if not after:
                continue
            special += sign
            then = names.get(after) or markers[after]
            if then is not None:
                ways.append(f"{literal(sign)} {then}")
        others = "".join(_escape(sign, "]^-[") for sign in special)
        return " | ".join([f"[^{others}] {names['']}", *ways])
