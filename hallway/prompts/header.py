"""The header of a prompt file: what stands between two lines of ``---``.

It looks like the front matter of Markdown files, which is YAML. Python cannot
read YAML by itself, and all of it would be far more than a prompt needs, so
this is a small part::

    ---
    title: Plan my day               # a text; quotation marks are optional
    arguments:                       # names with values, indented
      day: Which day
      tone:
        description: How it should sound
        choices: [friendly, strict]  # a list
      length: {description: How long, default: short}
    ---

All values are texts, or lists and dicts of texts.
"""

from __future__ import annotations

import re

from .expressions import TemplateError

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable
    from typing import Any

_FENCE = re.compile(r"---[ \t]*\r?\n")
_KEY = re.compile(r"(\"[^\"]*\"|'[^']*'|[^\s:#\"'\[\]{}-][^:#]*?)\s*:(?:\s+(.*))?")
_COMMENT = re.compile(r"\s+#.*")
_INDENTATION = "the space at the beginning of this line does not fit the lines before it"
_QUOTED = re.compile(r"\"(?:[^\"\\]|\\.)*\"|'(?:[^']|'')*'")
_PLAIN = re.compile(r"[^,\[\]{}]+")
_PLAIN_NAME = re.compile(r"[^,\[\]{}:]+")
_QUOTE_IT = "If it is a text, put it in quotation marks"


def split(text: str) -> tuple[dict[str, Any], str, int]:
    """Take a file apart: the header, the text, and the line where that begins."""
    text = text.removeprefix("\ufeff")
    fence = _FENCE.match(text)
    if fence is None:
        return {}, text, 1
    lines = text[fence.end() :].splitlines()
    for number, line in enumerate(lines):
        if line.rstrip() == "---":
            header = _Reader(lines[:number]).read()
            rest = text[fence.end() :].split("\n", number + 1)
            return header, rest[number + 1] if len(rest) > number + 1 else "", number + 3
    raise TemplateError("the header has no end; a line with --- is missing", 1)


class _Reader:
    """Reads indented lines. The first one is line 2 of the file."""

    def __init__(self, lines: list[str]) -> None:
        self._lines = lines
        self._at = 0

    def _error(self, message: str) -> TemplateError:
        return TemplateError(message, self._at + 2)

    def read(self) -> dict[str, Any]:
        first = self._next()
        if first is None:
            return {}
        found = self._names(first[0])
        if self._next() is not None:
            raise self._error(_INDENTATION)
        return found

    def _next(self) -> tuple[int, str] | None:
        """The next line with something in it: its indentation, and the rest."""
        while self._at < len(self._lines):
            line = self._lines[self._at].rstrip()
            content = line.lstrip(" ")
            if content.startswith("\t"):
                raise self._error("use spaces instead of tabs at the beginning of a line")
            if content and not content.startswith("#"):
                return len(line) - len(content), content
            self._at += 1
        return None

    def _block(self, least: int) -> Any:
        """The lines that belong together: a dict or a list. None if there are none."""
        first = self._next()
        if first is None or first[0] < least:
            return None
        found = self._list(first[0]) if first[1].startswith("- ") else self._names(first[0])
        following = self._next()
        if following is not None and following[0] > first[0]:
            raise self._error(_INDENTATION)
        return found

    def _list(self, depth: int) -> list[Any]:
        items: list[Any] = []
        while (line := self._next()) is not None and line[0] == depth:
            content = line[1]
            if not content.startswith("- "):
                break
            rest = content[2:].lstrip()
            if _KEY.fullmatch(rest) and rest[0] not in "\"'":
                # Several names with values, of which the first is on this line.
                self._lines[self._at] = " " * (depth + len(content) - len(rest)) + rest
                items.append(self._block(depth + 1))
            else:
                items.append(_Line(rest, self._error).read())
                self._at += 1
        return items

    def _names(self, depth: int) -> dict[str, Any]:
        values: dict[str, Any] = {}
        while (line := self._next()) is not None and line[0] == depth:
            content = line[1]
            match = _KEY.fullmatch(content)
            if match is None:
                raise self._error(f"{content[:40]!r} should look like this: name: value")
            key = _unquoted(match[1])
            if key in values:
                raise self._error(f"{key} is there twice")
            rest = (match[2] or "").strip()
            if rest and rest not in ("|", ">") and not rest.startswith("#"):
                values[key] = _Line(rest, self._error).read()
                self._at += 1
                continue
            self._at += 1
            if rest in ("|", ">"):
                values[key] = self._text(depth, "\n" if rest == "|" else " ")
                continue
            following = self._next()
            # A list may begin right below its name.
            is_list = following is not None and following[1].startswith("- ")
            values[key] = self._block(depth if is_list else depth + 1)
        return values

    def _text(self, depth: int, between: str) -> str:
        """A text of several lines."""
        lines: list[str] = []
        while self._at < len(self._lines):
            line = self._lines[self._at].rstrip()
            if line and len(line) - len(line.lstrip(" ")) <= depth:
                break
            lines.append(line)
            self._at += 1
        indents = [len(line) - len(line.lstrip(" ")) for line in lines if line]
        cut = min(indents, default=0)
        return between.join(line[cut:] for line in lines).strip()


class _Line:
    """Reads a value that stands in one line."""

    def __init__(self, text: str, error: Callable[[str], TemplateError]) -> None:
        self._text = text
        self._at = 0
        self._error = error

    def read(self) -> Any:
        text = self._text
        if text.startswith("{{"):
            return text  # an expression
        if text[:1] not in ("[", "{", '"', "'"):
            return _COMMENT.sub("", text)
        is_text = text[0] in "\"'"
        value = self._quoted() if is_text else self._collection()
        rest = text[self._at :]
        if not rest.strip() or _COMMENT.fullmatch(rest):
            return value
        if is_text:
            return _COMMENT.sub("", text)  # it only begins with a quotation
        raise self._error(f"{rest.strip()[:20]!r} is not expected there. {_QUOTE_IT}")

    def _next(self) -> str:
        """The next sign that is no space."""
        while self._text[self._at : self._at + 1].isspace():
            self._at += 1
        return self._text[self._at : self._at + 1]

    def _quoted(self) -> str:
        match = _QUOTED.match(self._text, self._at)
        if match is None:
            raise self._error("a quotation mark is missing at the end")
        self._at = match.end()
        return _unquoted(match[0])

    def _collection(self) -> list[Any] | dict[str, Any]:
        """``[a, b]`` or ``{a: b, c: d}``."""
        is_list = self._text[self._at] == "["
        items: list[Any] = []
        values: dict[str, Any] = {}
        end = "]" if is_list else "}"
        kind = "a list" if is_list else "this"
        self._at += 1
        while (sign := self._next()) != end:
            if not sign:
                raise self._error(f"{kind} needs a {end} at the end of the same line. {_QUOTE_IT}")
            if is_list:
                items.append(self._item(_PLAIN))
            else:
                name = self._item(_PLAIN_NAME)
                if not isinstance(name, str) or self._next() != ":":
                    raise self._error("inside of { } it should look like this: name: value")
                self._at += 1
                values[name] = None if self._next() in (",", "}") else self._item(_PLAIN)
            sign = self._next()
            if sign == ",":
                self._at += 1
            elif sign and sign != end:
                raise self._error(f"{self._text[self._at :][:20]!r} is not expected in {kind}")
        self._at += 1
        return items if is_list else values

    def _item(self, plain: re.Pattern[str]) -> Any:
        sign = self._next()
        if sign and sign in "\"'":
            return self._quoted()
        if sign and sign in "[{":
            return self._collection()
        match = plain.match(self._text, self._at)
        if match is None:
            raise self._error(f"{self._text[self._at :][:20]!r} is not expected there. {_QUOTE_IT}")
        self._at = match.end()
        return match[0].strip()


def _unquoted(text: str) -> str:
    if len(text) > 1 and text[0] == text[-1] == '"':
        return re.sub(r"\\(.)", lambda m: {"n": "\n", "t": "\t"}.get(m[1], m[1]), text[1:-1])
    if len(text) > 1 and text[0] == text[-1] == "'":
        return text[1:-1].replace("''", "'")
    return text
