"""Filters, tests and operators of templates."""

from __future__ import annotations

import json
import operator

from ..errors import ToolError
from ..kit.content import shorten
from ..kit.reply import Reply

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable, Iterable
    from typing import Any


def similar(name: str, known: Iterable[str]) -> str:
    """A hint for a misspelt name."""
    from difflib import get_close_matches

    names = [other for other in known if not other.startswith("_")]
    found = get_close_matches(name, names, n=1)
    if found:
        return f". Did you mean {found[0]}?"
    return f". There are: {', '.join(sorted(names))}" if 0 < len(names) <= 12 else ""


# -- values --------------------------------------------------------------


class Later:
    """Stands for the answer to a step that no model has given yet.

    It can be a part of a text, but nothing can depend on it.
    """

    __slots__ = ("number", "reason")
    __hash__ = None  # type: ignore[assignment]

    def __init__(self, number: int, reason: str) -> None:
        self.number = number
        self.reason = reason

    def __str__(self) -> str:
        return f"(your result of step {self.number})"

    def refuse(self, *_: object) -> Any:
        raise ToolError(f"this depends on the answer of a language model. {self.reason}")

    __bool__ = __contains__ = __eq__ = __iter__ = __len__ = __getitem__ = refuse


def text(value: Any) -> str:
    """How a value appears in a prompt."""
    if isinstance(value, str):
        return value
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        # Nobody wants to read 0.30000000000000004 or 3.0.
        return f"{value:.12g}"
    if isinstance(value, (list, dict)):
        return json.dumps(value, ensure_ascii=False, default=text)
    return str(value)


def _data(value: Any) -> Any:
    """What a tool or resource has returned is a text, but may contain more."""
    if isinstance(value, Reply) and isinstance(value.data, (list, dict)):
        return value.data
    return value


def is_true(value: Any) -> bool:
    """Whether a condition is fulfilled.

    A query without results is false, although its text says so in many words.
    """
    if isinstance(value, Reply) and isinstance(value.data, (list, dict, bytes)):
        return bool(value.data)
    return bool(value)


def pick(value: Any, key: Any) -> Any:
    """Something inside of a value, or None if it is not there.

    Data often lacks something. But asking a text or a list for a name is always
    a mistake.
    """
    value = _data(value)
    if isinstance(value, dict):
        found = value.get(key)
        return value.get(text(key)) if found is None else found
    if isinstance(value, (list, str)) and isinstance(key, int):
        return value[key] if -len(value) <= key < len(value) else None
    if isinstance(value, Later):
        value.refuse()
    if _is_missing(value):
        return None
    if isinstance(value, list):
        raise ToolError(
            f"this is a list, so {text(key)} is something that its items have. For the first one, "
            f"write [0].{text(key)}, and for all of them |map({text(key)!r})"
        )
    if isinstance(value, (str, int, float)):
        raise ToolError(f"there is no {text(key)} in this: {text(value)[:50]!r}")
    raise ToolError(f"{text(key)} cannot be read from this")


# -- operators -----------------------------------------------------------


def _is_missing(value: Any) -> bool:
    """Forms send an empty text for what is not filled in, so that counts as missing."""
    return value is None or (isinstance(value, str) and not value)


def _as_number(value: Any) -> int | float | None:
    """Arguments and tables only contain texts, so a text may also be a number."""
    if isinstance(value, Later):
        value.refuse()
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, str):
        for kind in (int, float):
            try:
                found: int | float = kind(value)
            except ValueError:
                continue
            return found if found - found == 0 else None  # no infinity
    return None


def _number(value: Any) -> int | float:
    found = _as_number(value)
    if found is not None:
        return found
    if _is_missing(value):
        raise ToolError("a number is missing here. If that may happen, write |default(0) behind it")
    raise ToolError(f"{text(value)[:50]!r} is not a number")


def _add(left: Any, right: Any) -> Any:
    for kind in (str, list):
        if isinstance(left, kind) and isinstance(right, kind):
            return left + right  # type: ignore[operator]
    if isinstance(left, str) or isinstance(right, str):
        raise ToolError(
            "a text and a number cannot be added. To write them one after the other, "
            "use ~ instead of +"
        )
    return _number(left) + _number(right)


def _divide(function: Callable[[Any, Any], Any]) -> Callable[[Any, Any], Any]:
    def divide(left: Any, right: Any) -> Any:
        divisor = _number(right)
        if not divisor:
            raise ToolError("nothing can be divided by zero")
        return function(_number(left), divisor)

    return divide


def _compare(function: Callable[[Any, Any], bool]) -> Callable[[Any, Any], bool]:
    def compare(left: Any, right: Any) -> bool:
        if _is_missing(left) or _is_missing(right):
            return False  # nobody knows
        numbers = _as_number(left), _as_number(right)
        if None in numbers and isinstance(left, str) and isinstance(right, str):
            return function(left, right)
        return function(_number(left), _number(right))

    return compare


def _equal(left: Any, right: Any) -> bool:
    """``count == 3`` is true for the argument "3" as well."""
    if left == right:
        return True
    is_mixed = isinstance(left, str) != isinstance(right, str)
    return is_mixed and None not in (left, right) and text(left) == text(right)


def _contains(left: Any, right: Any) -> bool:
    if isinstance(right, str):
        return text(left) in right
    if right is None or isinstance(right, (int, float)):
        return False
    return any(_equal(left, item) for item in right)


COMPARISONS: dict[str, Callable[[Any, Any], Any]] = {
    "==": _equal,
    "!=": lambda left, right: not _equal(left, right),
    "<": _compare(operator.lt),
    ">": _compare(operator.gt),
    "<=": _compare(operator.le),
    ">=": _compare(operator.ge),
    "in": _contains,
    "not in": lambda left, right: not _contains(left, right),
}
CALCULATIONS: dict[str, Callable[[Any, Any], Any]] = {
    "+": _add,
    "-": lambda left, right: _number(left) - _number(right),
    "*": lambda left, right: _number(left) * _number(right),
    "/": _divide(operator.truediv),
    "//": _divide(operator.floordiv),
    "%": _divide(operator.mod),
}

# -- tests ---------------------------------------------------------------

TESTS: dict[str, Callable[[Any], bool]] = {
    "defined": lambda value: value is not None,
    "undefined": lambda value: value is None,
    "none": lambda value: value is None,
    "empty": lambda value: value is None or _data(value) in ("", [], {}),
    "string": lambda value: isinstance(value, str),
    "number": lambda value: isinstance(value, (int, float)) and not isinstance(value, bool),
}

# -- filters -------------------------------------------------------------


def items(value: Any) -> list[Any]:
    """What a loop goes through."""
    value = _data(value)
    if value is None or (isinstance(value, str) and not value):
        return []
    if isinstance(value, (str, int, float)):
        raise ToolError(
            f"{text(value)[:50]!r} is not a list. For the lines of a text, write |lines behind it"
        )
    return list(value)


def pairs(value: Any) -> list[Any]:
    """What a loop with two names goes through."""
    value = _data(value)
    return [[key, item] for key, item in value.items()] if isinstance(value, dict) else items(value)


def parts(value: Any, size: int) -> list[str]:
    """Pieces of a long text that a small model can read one by one.

    They end between two paragraphs if possible, or else between lines or words.
    """
    rest = text(value).strip()
    size = max(100, int(size))
    found = []
    while len(rest) > size:
        for between in ("\n\n", "\n", " "):
            end = rest.rfind(between, size // 2, size)
            if end > 0:
                break
        else:
            end = size
        found.append(rest[:end].rstrip())
        rest = rest[end:].strip("\n")
    return [*found, rest] if rest else found


def _lines(value: Any) -> list[str]:
    return [line for line in text(value).splitlines() if line.strip()]


def _parsed(value: Any) -> Any:
    value = _data(value)
    if not isinstance(value, str):
        return value
    try:
        return json.loads(value)
    except ValueError:
        raise ToolError(f"this is not JSON: {value[:50]!r}") from None


def _joined(value: Any, between: str = "", attribute: str | None = None) -> str:
    found = items(value)
    if attribute is not None:
        found = [pick(item, attribute) for item in found]
    return text(between).join(map(text, found))


def _mapped(value: Any, name: str | None = None, *, attribute: str | None = None) -> list[Any]:
    """What is under this name in each item, or what a filter makes of each."""
    found = items(value)
    if attribute is None and name in FILTERS and not any(isinstance(i, dict) for i in found):
        return [FILTERS[name](item) for item in found]
    return [pick(item, name if attribute is None else attribute) for item in found]


def _sorted(value: Any, attribute: str | None = None, reverse: bool = False) -> list[Any]:
    found = items(value)
    keys = [item if attribute is None else pick(item, attribute) for item in found]
    are_numbers = all(_is_missing(key) or _as_number(key) is not None for key in keys)

    def order(pair: tuple[Any, Any]) -> tuple[bool, Any]:
        key = pair[0]
        if _is_missing(key):
            return not reverse, 0 if are_numbers else ""  # to the end, in any case
        return bool(reverse), _as_number(key) if are_numbers else text(key).casefold()

    pairs = sorted(zip(keys, found, strict=True), key=order, reverse=reverse)
    return [item for _, item in pairs]


def _unique(value: Any) -> list[Any]:
    found: list[Any] = []
    for item in items(value):
        if item not in found:
            found.append(item)
    return found


def _round(value: Any, digits: int = 0) -> int | float:
    number = round(_number(value), digits)
    return int(number) if digits <= 0 else number


def _prefixed(value: Any, prefix: str) -> str:
    return "\n".join(f"{prefix}{line}".rstrip() for line in text(value).splitlines())


def _indented(value: Any, width: int = 4, first: bool = False) -> str:
    """The first line usually stands where it is put in, so it is left alone."""
    found = _prefixed(value, " " * min(int(width), 40))
    return found if first else found.lstrip(" ")


def _least(function: Callable[..., Any]) -> Callable[..., Any]:
    def least(value: Any, attribute: str | None = None) -> Any:
        found = [
            item
            for item in _sorted(value, attribute)
            if not _is_missing(item if attribute is None else pick(item, attribute))
        ]
        return function(found) if found else None

    return least


def _length(value: Any) -> int:
    value = _data(value)
    return len(value) if isinstance(value, (list, dict)) else len(text(value))


def _default(value: Any, other: Any = "", boolean: bool = False) -> Any:
    """Something else if it is missing. With ``boolean``, also if it is false, as in Jinja."""
    return other if _is_missing(value) or (boolean and not is_true(value)) else value


def _end(position: int) -> Callable[..., Any]:
    """The first or last item, or with a number that many of them."""

    def end(value: Any, count: Any = None) -> Any:
        value = _data(value)
        found = value if isinstance(value, str) else items(value)
        if count is None:
            return pick(found, position)
        size = max(0, int(_number(count)))
        return found[:size] if position == 0 else found[max(0, len(found) - size) :]

    return end


def _total(value: Any, attribute: str | None = None) -> int | float:
    found = [item if attribute is None else pick(item, attribute) for item in items(value)]
    return sum(_number(item) for item in found if not _is_missing(item))


FILTERS: dict[str, Callable[..., Any]] = {
    "capitalize": lambda value: text(value)[:1].upper() + text(value)[1:],
    "count": _length,
    "default": _default,
    "first": _end(0),
    "float": lambda value: float(_number(value)),
    "indent": _indented,
    "int": lambda value: int(_number(value)),
    "items": pairs,
    "join": _joined,
    "json": _parsed,
    "last": _end(-1),
    "length": _length,
    "limit": lambda value, size: shorten(text(value), int(size), ""),
    "lines": _lines,
    "list": items,
    "lower": lambda value: text(value).lower(),
    "map": _mapped,
    "max": _least(lambda found: found[-1]),
    "min": _least(lambda found: found[0]),
    "parts": parts,
    "quote": lambda value: _prefixed(value, "> "),
    "replace": lambda value, old, new="": text(value).replace(text(old), text(new)),
    "reverse": lambda value: items(value)[::-1],
    "round": _round,
    "sort": _sorted,
    "split": lambda value, by=None: text(value).split(by or None),
    "string": text,
    "sum": _total,
    "title": lambda value: text(value).title(),
    "tojson": lambda value: json.dumps(_data(value), ensure_ascii=False, default=text),
    "trim": lambda value: text(value).strip(),
    "unique": _unique,
    "upper": lambda value: text(value).upper(),
}
#: These also accept names that do not exist.
FORGIVING = {"default"}
