"""URI templates (RFC 6570): filling in addresses, and taking them apart.

``notes://{year}/{name}{?lines}`` stands for a whole family of addresses. A
client fills in the values, and the server has to find out what was filled in.
The standard describes only the first direction, because the second can have
several solutions. Here, the first variable gets as much as possible.

Addresses come from clients and from language models, so taking them apart must
not take long for any of them. The time grows with the length of the address
times the number of variables; there is nothing to try out again and again, as
regular expressions do.
"""

from __future__ import annotations

import re

from ..errors import HallwayError
from .uri import MAX_LENGTH, RESERVED, UNRESERVED, normalize, quote, unquote

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Mapping
    from typing import Any

MAX_VARIABLES = 32

_EXPRESSION = re.compile(r"\{([+#./;?&]?)([^{}]*)\}")
_VARIABLE = re.compile(
    r"((?:[A-Za-z0-9_]|%[0-9A-Fa-f]{2})(?:\.?(?:[A-Za-z0-9_]|%[0-9A-Fa-f]{2}))*)"
    r"(?:(\*)|:([1-9][0-9]{0,3}))?"
)
_PERCENT = re.compile(r"(%[0-9A-Fa-f]{2})")
#: Characters that must not appear outside of the braces.
_FORBIDDEN = re.compile(r"[\x00-\x20\x7f\"<>\\^`{|}]|%(?![0-9A-Fa-f]{2})")

#: Per operator: what comes first, what is between two values, whether the
#: names are written as well, and what follows a name without a value.
_STYLES = {
    "": ("", ",", False, ""),
    "+": ("", ",", False, ""),
    "#": ("#", ",", False, ""),
    ".": (".", ".", False, ""),
    "/": ("/", "/", False, ""),
    ";": (";", ";", True, ""),
    "?": ("?", "&", True, "="),
    "&": ("&", "&", True, "="),
}


class TemplateError(HallwayError):
    """A URI template is wrong, or cannot be used in this way."""


class _Variable:
    __slots__ = ("explode", "length", "name")

    def __init__(self, name: str, explode: bool, length: int | None) -> None:
        self.name = name
        self.explode = explode
        self.length = length


class _Expression:
    __slots__ = ("operator", "variables")

    def __init__(self, operator: str, variables: list[_Variable]) -> None:
        self.operator = operator
        self.variables = variables

    def expand(self, values: Mapping[str, Any]) -> str:
        first, separator, named, empty = _STYLES[self.operator]
        found: list[str] = []
        for variable in self.variables:
            value = values.get(variable.name)
            if isinstance(value, (list, tuple)):
                items = [self._encode(item) for item in value if item is not None]
            elif isinstance(value, dict):
                between = "=" if variable.explode else ","
                items = [
                    f"{self._encode(key)}{between}{self._encode(item)}"
                    for key, item in value.items()
                    if item is not None
                ]
            elif value is None:
                continue
            else:
                text = _text(value)[: variable.length]
                items = [self._encode(text)]
            if not items:
                continue  # nothing in it is the same as nothing at all
            if isinstance(value, (list, tuple, dict)):
                if variable.length is not None:
                    raise TemplateError(f"{variable.name} must be a text, not a list")
                if variable.explode:
                    if named and not isinstance(value, dict):
                        items = [_named(variable.name, item, empty) for item in items]
                    found += items
                    continue
            joined = ",".join(items)
            found.append(_named(variable.name, joined, empty) if named else joined)
        return first + separator.join(found) if found else ""

    def _encode(self, value: Any) -> str:
        text = _text(value)
        if self.operator not in ("+", "#"):
            return quote(text)
        # What looks like an encoded character stays as it is.
        pieces = _PERCENT.split(text)
        return "".join(
            piece if index % 2 else quote(piece, UNRESERVED | RESERVED)
            for index, piece in enumerate(pieces)
        )


def _named(name: str, value: str, empty: str) -> str:
    return f"{name}={value}" if value else name + empty


def _text(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


class _Part:
    """One step when an address is taken apart: a fixed text or a variable."""

    __slots__ = ("name", "prefix", "split", "stops")

    def __init__(self, prefix: str, name: str | None = None, stops: str = "", split: str = ""):
        #: A fixed text, or what comes right before the value.
        self.prefix = prefix
        self.name = name
        #: The value ends at each of these characters.
        self.stops = stops
        #: What separates the items of a list.
        self.split = split


class Template:
    """A URI template. Raises :class:`TemplateError` if it is not correct."""

    __slots__ = (
        "_fragment",
        "_lists",
        "_parts",
        "_pieces",
        "_query",
        "names",
        "optional",
        "start",
        "text",
    )

    def __init__(self, text: str) -> None:
        self.text = text
        self._pieces = _parse(text)
        expressions = [piece for piece in self._pieces if isinstance(piece, _Expression)]
        #: The variables, in the order in which they appear.
        self.names = tuple(dict.fromkeys(v.name for piece in expressions for v in piece.variables))
        #: Those after a question mark or a number sign. They may be left out.
        self.optional = frozenset(
            v.name
            for piece in expressions
            if piece.operator in ("?", "&", "#")
            for v in piece.variables
        )
        self._parts: list[_Part] | None = None
        self._lists: set[str] = set()
        #: What the address calls the variables after the question mark, and
        #: their names. None if there is no question mark.
        self._query: dict[str, str] | None = None
        self._fragment: str | None = None
        first = self._pieces[0] if self._pieces else ""
        #: What every address begins with.
        self.start = normalize(first) if isinstance(first, str) else ""

    def __repr__(self) -> str:
        return f"Template({self.text!r})"

    @property
    def weight(self) -> tuple[int, int]:
        """If several templates match, the one with the largest weight fits best."""
        fixed = sum(len(piece) for piece in self._pieces if isinstance(piece, str))
        return fixed, -len(self.names)

    def expand(self, values: Mapping[str, Any]) -> str:
        """Fill in the values. Those that are missing or None are left out."""
        return "".join(
            quote(piece, UNRESERVED | RESERVED | {"%"})
            if isinstance(piece, str)
            else piece.expand(values)
            for piece in self._pieces
        )

    # -- the other direction ---------------------------------------------

    def match(self, uri: str) -> dict[str, Any] | None:
        """The values that lead to this address, or None if there are none.

        Values are texts, or lists of texts for variables such as ``{path*}``.
        One like that after the question mark also takes all parameters that
        have no variable of their own, as a dict. Variables without a value are
        left out.
        """
        return self.match_normalized(normalize(uri)) if len(uri) <= MAX_LENGTH else None

    def match_normalized(self, text: str) -> dict[str, Any] | None:
        """Like :meth:`match`, for an address that :func:`normalize` returned."""
        if not text.startswith(self.start):
            return None
        parts = self.compile()
        values: dict[str, Any] = {}
        if self._fragment is not None:
            text, _, fragment = text.partition("#")
            if fragment:
                values[self._fragment] = unquote(fragment)
        if self._query is not None:
            text, _, query = text.partition("?")
            if not self._read_query(query, values):
                return None
        found = _take_apart(parts, text)
        return None if found is None else {**found, **values}

    def compile(self) -> list[_Part]:
        """Prepare for :meth:`match`.

        Raises :class:`TemplateError` if values could not be found again.
        """
        if self._parts is not None:
            return self._parts
        if len(self.names) > MAX_VARIABLES:
            raise TemplateError(f"{self.text}: more than {MAX_VARIABLES} variables")
        operators = [piece.operator for piece in self._pieces if isinstance(piece, _Expression)]
        ends = ("#" if "#" in operators else "") + ("?" if "?" in operators else "")
        parts: list[_Part] = []
        seen: set[str] = set()
        for piece in self._pieces:
            if isinstance(piece, str):
                if self._query is not None or self._fragment is not None:
                    raise TemplateError(
                        f"{self.text}: nothing can follow after {{?...}} or {{#...}}"
                    )
                fixed = normalize(piece) if not parts else normalize("x:" + piece)[2:]
                parts.append(_Part(fixed))
                continue
            for variable in piece.variables:
                if variable.name in seen:
                    raise TemplateError(f"{self.text}: {variable.name} appears twice")
                seen.add(variable.name)
            self._add_expression(piece, parts, ends)
        self._parts = parts
        return parts

    def _add_expression(self, piece: _Expression, parts: list[_Part], ends: str) -> None:
        operator, variables = piece.operator, piece.variables
        if operator == "?" or (operator == "&" and self._query is not None):
            if self._query is not None and operator == "?":
                raise TemplateError(f"{self.text}: {{?...}} appears twice")
            self._query = self._query or {}
            self._query.update((unquote(variable.name), variable.name) for variable in variables)
            self._lists.update(variable.name for variable in variables if variable.explode)
            return
        if self._query is not None or self._fragment is not None:
            raise TemplateError(f"{self.text}: nothing can follow after {{?...}} or {{#...}}")
        if operator == "#" and len(variables) == 1:
            self._fragment = variables[0].name
            return
        if operator in ("&", "#") or (operator == ";" and any(v.explode for v in variables)):
            raise TemplateError(f"{self.text}: this server cannot take {{{operator}...}} apart")
        first, separator, named, _ = _STYLES[operator]
        several = len(variables) > 1
        for index, variable in enumerate(variables):
            prefix = separator if index else first
            split = separator if variable.explode else ""
            stops = ends if operator == "+" else "/?#"
            if named:
                prefix += f"{variable.name}="
                stops += ";"
            elif several and separator not in stops:
                stops += separator
            if variable.explode:
                stops = stops.replace(separator, "")
            part = _Part(prefix, variable.name, stops, split)
            if parts and parts[-1].name is not None:
                self._separate(parts[-1], part)
            parts.append(part)

    def _separate(self, first: _Part, second: _Part) -> None:
        """Make sure that it is clear where one value ends and the next begins."""
        mark = second.prefix[:1]
        if not mark:
            is_clear = not set(first.stops) <= set(second.stops)
        elif "/" in first.stops and mark in RESERVED and mark not in first.stops:
            # In the values of {name}, these characters are encoded.
            first.stops += mark
            is_clear = True
        else:
            is_clear = mark in first.stops
        if not is_clear:
            raise TemplateError(
                f"{self.text}: {{{first.name}}} would take everything that belongs to "
                f"{{{second.name}}}; write something between them"
            )

    def _read_query(self, query: str, values: dict[str, Any]) -> bool:
        others: dict[str, str] = {}
        for pair in query.split("&"):
            if not pair:
                continue
            written, _, text = pair.partition("=")
            value = unquote(text.replace("+", " "))  # as in web forms
            name = (self._query or {}).get(unquote(written))
            if name is None:
                others[unquote(written)] = value
            elif name in self._lists:
                values.setdefault(name, []).append(value)
            elif value:
                values[name] = value
        if others:
            collector = next((name for name in self._lists if name not in values), None)
            if collector is None:
                return False
            values[collector] = others
        return True


def _parse(text: str) -> list[str | _Expression]:
    pieces: list[str | _Expression] = []
    position = 0
    for match in _EXPRESSION.finditer(text):
        if match.start() > position:
            pieces.append(text[position : match.start()])
        variables = []
        for name in match[2].split(","):
            variable = _VARIABLE.fullmatch(name)
            if variable is None:
                raise TemplateError(f"{text}: {name!r} is not a variable")
            length = None if variable[3] is None else int(variable[3])
            variables.append(_Variable(variable[1], variable[2] is not None, length))
        pieces.append(_Expression(match[1], variables))
        position = match.end()
    if position < len(text):
        pieces.append(text[position:])
    for piece in pieces:
        wrong = _FORBIDDEN.search(piece) if isinstance(piece, str) else None
        if wrong is not None:
            raise TemplateError(f"{text}: {wrong[0]!r} is not possible here")
    return pieces


def _take_apart(parts: list[_Part], text: str) -> dict[str, Any] | None:
    """Find the values of the variables, from the last one to the first.

    For every part, and for every position at which it could begin, this notes
    where it ends if all the parts after it are to fit as well.
    """
    size = len(text)
    fits = [False] * size + [True]
    all_ends: list[list[int]] = []
    for part in reversed(parts):
        ends = [-1] * (size + 1)
        prefix = part.prefix
        if part.name is None:
            start = text.find(prefix)
            while start >= 0:
                if fits[start + len(prefix)]:
                    ends[start] = start + len(prefix)
                start = text.find(prefix, start + 1)
        else:
            longest = _longest(text, part.stops, fits)
            for position in range(size + 1):
                start = position + len(prefix)
                if start <= size and longest[start] >= 0 and text.startswith(prefix, position):
                    ends[position] = longest[start]
                elif fits[position]:
                    ends[position] = position  # it is not there
        all_ends.append(ends)
        fits = [end >= 0 for end in ends]
    if not fits[0]:
        return None
    values: dict[str, Any] = {}
    position = 0
    for part, ends in zip(parts, reversed(all_ends), strict=True):
        end = ends[position]
        value = text[position + len(part.prefix) : end]
        if part.name is not None and value:
            if part.split:
                values[part.name] = [unquote(item) for item in value.split(part.split)]
            else:
                values[part.name] = unquote(value)
        position = end
    return values


def _longest(text: str, stops: str, fits: list[bool]) -> list[int]:
    """For every position: how far a value that begins there may reach."""
    reach = [-1] * len(fits)
    farthest = -1
    for position in range(len(text), -1, -1):
        if position < len(text) and text[position] in stops:
            farthest = -1
        if farthest < 0 and fits[position]:
            farthest = position
        reach[position] = farthest
    return reach
