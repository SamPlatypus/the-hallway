"""What stands between ``{{`` and ``}}``: values, operators, filters and calls.

An expression becomes a function that is called with a :class:`Scope`. There is
no ``eval``: it can reach the values and functions in its scope, and nothing
else. Attributes of Python objects are out of reach.

Names have to exist, because a misspelt one should not go unnoticed. But data
from tools and files often lacks something, so what is missing in there is just
empty.
"""

from __future__ import annotations

import re
from contextlib import contextmanager

from ..errors import ToolError
from . import filters

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator
    from typing import Any

    from .template import Runtime

    Value = Callable[["Scope"], Any]

#: How deeply expressions and blocks may be nested.
MAX_DEPTH = 40
#: How many rounds all loops of a template may have together.
MAX_ROUNDS = 100_000
#: How long a text or a list may become. A loop that doubles one gets there soon.
MAX_SIZE = 5_000_000
_MAX_NUMBER = 10**30

_TOKEN = re.compile(
    r"""\s*(?:
        (?P<number>[0-9]+(?:\.[0-9]+)?)
        |(?P<text>"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*')
        |(?P<name>[^\W\d]\w*)
        |(?P<sign>==|!=|<=|>=|//|[-+*/%~|.,:()\[\]{}<>=])
    )""",
    re.VERBOSE | re.DOTALL,
)
_ESCAPED = re.compile(r"\\(.)", re.DOTALL)
_ESCAPES = {"n": "\n", "t": "\t", "r": "\r"}
_CONSTANTS = {"true": True, "false": False, "none": None}
_WORDS = {"and", "or", "not", "in", "is", "if", "else"}


class TemplateError(ToolError):
    """A template is wrong, or cannot be filled. Knows where."""

    def __init__(self, message: str, line: int = 0, name: str = "") -> None:
        self.message = message
        self.line = line
        self.name = name
        super().__init__(message)

    def __str__(self) -> str:
        place = ", ".join(filter(None, [self.name, f"line {self.line}" if self.line else ""]))
        return f"{place}: {self.message}" if place else self.message


class Scope:
    """The values and functions that a template can use while it is filled in."""

    __slots__ = ("_rounds", "functions", "runtime", "values")

    def __init__(
        self,
        values: dict[str, Any],
        functions: dict[str, Callable[..., Any]],
        runtime: Runtime,
    ) -> None:
        self.values = values
        self.functions = functions
        self.runtime = runtime
        self._rounds = 0

    @contextmanager
    def bound(self, names: Iterable[str]) -> Iterator[None]:
        """Forget afterwards what happened to these names."""
        before = {name: self.values[name] for name in names if name in self.values}
        try:
            yield
        finally:
            for name in names:
                self.values.pop(name, None)
            self.values.update(before)

    def count(self) -> None:
        """Called for every round of a loop."""
        self._rounds += 1
        if self._rounds > MAX_ROUNDS:
            raise TemplateError(f"the loops have more than {MAX_ROUNDS} rounds")


class Use:
    """A place where a template uses a name that it has not defined itself."""

    __slots__ = ("is_guarded", "is_included", "line", "name")

    def __init__(
        self, name: str, line: int, is_guarded: bool = False, is_included: bool = False
    ) -> None:
        self.name = name
        self.line = line
        #: The template also works without it, such as in ``{% if name %}``.
        self.is_guarded = is_guarded
        #: Not the template itself uses it, but something that it includes.
        self.is_included = is_included


class Parser:
    """Turns the text of one expression after the other into functions.

    ``functions`` are the names of those that may be called.
    """

    def __init__(self, functions: Iterable[str]) -> None:
        self._functions = functions
        #: The names that the template defines itself.
        self.known: set[str] = set()
        #: The places where it needs others.
        self.uses: list[Use] = []
        #: The names of which somebody has checked that they are there.
        self.tested: set[str] = set()
        #: The calls: function, first argument if that is a fixed text, and line.
        self.calls: list[tuple[str, str | None, int]] = []
        self.line = 1
        self._tokens: list[tuple[str, str]] = []
        self._at = 0
        self._depth = 0

    # -- tokens ----------------------------------------------------------

    def begin(self, text: str, line: int) -> None:
        """Start with another piece of text."""
        self.line = line
        self._tokens = []
        self._at = 0
        position = 0
        text = text.rstrip()
        while position < len(text):
            match = _TOKEN.match(text, position)
            if match is None:
                rest = text[position:].strip()
                problem = "a text that never ends" if rest[0] in "\"'" else f"{rest[0]!r}"
                raise self.error(f"there is {problem} in {{{{ {text.strip()} }}}}")
            self._tokens.append((str(match.lastgroup), match[str(match.lastgroup)]))
            position = match.end()

    def error(self, message: str) -> TemplateError:
        return TemplateError(message, self.line)

    @property
    def is_done(self) -> bool:
        return self._at == len(self._tokens)

    def end(self) -> None:
        """Complain if something is left."""
        if not self.is_done:
            raise self.error(f"{self._tokens[self._at][1]!r} is not expected there")

    def accept(self, *wanted: str) -> str | None:
        """Take the next sign or word if it is one of these."""
        if self.is_done:
            return None
        kind, text = self._tokens[self._at]
        if kind == "text" or text not in wanted:
            return None
        self._at += 1
        return text

    def expect(self, wanted: str) -> None:
        if self.accept(wanted) is None:
            found = "the end" if self.is_done else repr(self._tokens[self._at][1])
            raise self.error(f"{wanted!r} is expected instead of {found}")

    def word(self) -> str:
        """Take what a statement begins with."""
        if self.is_done or self._tokens[self._at][0] != "name":
            raise self.error("a statement such as {% if ... %} is expected")
        self._at += 1
        return self._tokens[self._at - 1][1]

    def name(self, what: str = "a name") -> str:
        """Take a name."""
        if not self.is_done:
            kind, text = self._tokens[self._at]
            if kind == "name" and text not in _WORDS and text.lower() not in _CONSTANTS:
                self._at += 1
                return text
        found = "the end" if self.is_done else repr(self._tokens[self._at][1])
        raise self.error(f"{what} is expected instead of {found}")

    def text(self, what: str) -> str:
        """Take a text in quotation marks."""
        if not self.is_done and self._tokens[self._at][0] == "text":
            self._at += 1
            return _unescape(self._tokens[self._at - 1][1])
        raise self.error(f"{what} is expected, in quotation marks")

    def peek_text(self) -> str | None:
        """The text in quotation marks that comes next, if there is nothing else."""
        rest = self._tokens[self._at :]
        return _unescape(rest[0][1]) if len(rest) == 1 and rest[0][0] == "text" else None

    def options(self) -> dict[str, Value]:
        """Take all that follows as ``name=value name=value``, with or without commas."""
        found = {}
        while not self.is_done:
            name = self.name()
            self.expect("=")
            found[name] = self.expression()
            self.accept(",")
        return found

    # -- expressions, from the loosest operator to the tightest ----------

    def expression(self) -> Value:
        self._depth += 1
        if self._depth > MAX_DEPTH:
            raise self.error("this is nested too deeply")
        try:
            return self._choice()
        finally:
            self._depth -= 1

    def loop_values(self) -> Value:
        """What a loop goes through. An ``if`` behind it is not a part of it."""
        return self._or()

    def condition(self) -> tuple[Value, set[str]]:
        """An expression that only decides something, and the names in it."""
        first = len(self.uses)
        value = self.expression()
        return value, self.guard(first)

    def guard(self, first: int) -> set[str]:
        """Note that the template can do without the names used since then."""
        for use in self.uses[first:]:
            use.is_guarded = True
        return {use.name for use in self.uses[first:]}

    def _choice(self) -> Value:
        first = len(self.uses)
        value = self._or()
        if self.accept("if") is None:
            return value
        middle = len(self.uses)
        condition = self._or()
        tested = self.guard(middle)
        other = self.expression() if self.accept("else") else _nothing
        for use in self.uses[first:]:
            use.is_guarded |= use.name in tested
        return lambda scope: (value if filters.is_true(condition(scope)) else other)(scope)

    def _or(self) -> Value:
        first = len(self.uses)
        left = self._and()
        while self.accept("or"):
            self.guard(first)
            left = _either(left, self._and())
        return left

    def _and(self) -> Value:
        first = len(self.uses)
        left = self._not()
        while self.accept("and"):
            tested = self.guard(first)
            middle = len(self.uses)
            left = _both(left, self._not())
            for use in self.uses[middle:]:
                use.is_guarded |= use.name in tested
        return left

    def _not(self) -> Value:
        count = 0
        while self.accept("not"):
            count += 1
        value = self._comparison()
        if not count:
            return value
        return lambda scope: filters.is_true(value(scope)) != bool(count % 2)

    def _comparison(self) -> Value:
        left = self._sum()
        while True:
            sign = self.accept("==", "!=", "<=", ">=", "<", ">", "in", "not")
            if sign is None:
                return left
            if sign == "not":
                self.expect("in")
                sign = "not in"
            left = _binary(filters.COMPARISONS[sign], left, self._sum())

    def _sum(self) -> Value:
        left = self._joined()
        while (sign := self.accept("+", "-")) is not None:
            left = _binary(filters.CALCULATIONS[sign], left, self._joined())
        return left

    def _joined(self) -> Value:
        left = self._product()
        while self.accept("~"):
            left = _binary(lambda a, b: filters.text(a) + filters.text(b), left, self._product())
        return left

    def _product(self) -> Value:
        left = self._negative()
        while (sign := self.accept("*", "//", "/", "%")) is not None:
            left = _binary(filters.CALCULATIONS[sign], left, self._negative())
        return left

    def _negative(self) -> Value:
        count = 0
        while self.accept("-"):
            count += 1
        value = self._filtered()
        if not count % 2:
            return value
        return lambda scope: filters.CALCULATIONS["-"](0, value(scope))

    def _filtered(self) -> Value:
        """A value with everything behind it: ``.name``, ``[0]``, ``|upper``, ``is defined``."""
        first = len(self.uses)
        value = self._simple()
        while True:
            if self.accept("."):
                value = _attribute(value, self._key())
            elif self.accept("["):
                value = _binary(filters.pick, value, self.expression())
                self.expect("]")
            elif self.accept("|"):
                name = self.name("the name of a filter")
                if name in filters.FORGIVING:
                    self.guard(first)
                    value = _forgiving(value)
                value = self._apply(name, value)
            elif self.accept("is"):
                negated = self.accept("not") is not None
                value = self._test(value, negated, first)
            else:
                return value

    def _key(self) -> str | int:
        if not self.is_done:
            kind, text = self._tokens[self._at]
            if kind in ("name", "number"):
                self._at += 1
                return int(text) if text.isdigit() else text
        raise self.error("a name is expected behind the dot")

    def _apply(self, name: str, value: Value) -> Value:
        function = filters.FILTERS.get(name)
        if function is None:
            raise self.error(f"there is no filter {name}{filters.similar(name, filters.FILTERS)}")
        arguments, options = self._arguments() if self.accept("(") else ([], {})

        def apply(scope: Scope) -> Any:
            return _called(name, function, [value, *arguments], options, scope)

        return apply

    def _test(self, value: Value, negated: bool, first: int) -> Value:
        name = "none" if self.accept("none", "None") else self.name("the name of a test")
        test = filters.TESTS.get(name)
        if test is None:
            raise self.error(f"there is no test {name}{filters.similar(name, filters.TESTS)}")
        self.guard(first)
        value = _forgiving(value)
        return lambda scope: test(value(scope)) != negated

    def _simple(self) -> Value:
        if self.is_done:
            raise self.error("something is missing at the end")
        kind, text = self._tokens[self._at]
        self._at += 1
        if kind == "number":
            number = float(text) if "." in text else int(text)
            return lambda _: number
        if kind == "text":
            given = _unescape(text)
            return lambda _: given
        if kind == "name" and text not in _WORDS:
            if text.lower() in _CONSTANTS:
                constant = _CONSTANTS[text.lower()]
                return lambda _: constant
            return self._call(text) if self.accept("(") else self._variable(text)
        if text == "(":
            value = self.expression()
            self.expect(")")
            return value
        if text == "[":
            items = self._list("]")
            return lambda scope: [item(scope) for item in items]
        if text == "{":
            return self._object()
        raise self.error(f"{text!r} is not expected there")

    def _list(self, end: str) -> list[Value]:
        items = []
        while not self.accept(end):
            items.append(self.expression())
            if not self.accept(","):
                self.expect(end)
                break
        return items

    def _object(self) -> Value:
        items = []
        while not self.accept("}"):
            key = self.expression()
            self.expect(":")
            items.append((key, self.expression()))
            if not self.accept(","):
                self.expect("}")
                break
        return lambda scope: {filters.text(key(scope)): value(scope) for key, value in items}

    def _arguments(self) -> tuple[list[Value], dict[str, Value]]:
        """What a function or filter is called with, up to the ``)``."""
        arguments: list[Value] = []
        options: dict[str, Value] = {}
        while not self.accept(")"):
            is_name = self._at + 1 < len(self._tokens) and self._tokens[self._at][0] == "name"
            if is_name and self._tokens[self._at + 1] == ("sign", "="):
                name = self._tokens[self._at][1]
                self._at += 2
                options[name] = self.expression()
            elif options:
                raise self.error("values with a name have to come last")
            else:
                arguments.append(self.expression())
            if not self.accept(","):
                self.expect(")")
                break
        return arguments, options

    def _call(self, name: str) -> Value:
        if name not in self._functions:
            hint = filters.similar(name, self._functions)
            raise self.error(f"there is no function {name}(){hint}")
        first = self._tokens[self._at] if not self.is_done else ("", "")
        arguments, options = self._arguments()
        self.calls.append((name, _unescape(first[1]) if first[0] == "text" else None, self.line))

        def call(scope: Scope) -> Any:
            return _called(f"{name}()", scope.functions[name], arguments, options, scope)

        return call

    def _variable(self, name: str) -> Value:
        if name not in self.known:
            if name in self._functions:
                raise self.error(f"{name} is a function, so write {name}(...)")
            self.uses.append(Use(name, self.line, name in self.tested))

        def look_up(scope: Scope) -> Any:
            try:
                return scope.values[name]
            except KeyError:
                raise _Missing(f"{name} is missing{filters.similar(name, scope.values)}") from None

        return look_up


class _Missing(TemplateError):
    """A name that does not exist."""


def _nothing(_: Scope) -> str:
    return ""


def _either(left: Value, right: Value) -> Value:
    def either(scope: Scope) -> Any:
        found = left(scope)
        return found if filters.is_true(found) else right(scope)

    return either


def _both(left: Value, right: Value) -> Value:
    def both(scope: Scope) -> Any:
        found = left(scope)
        return right(scope) if filters.is_true(found) else found

    return both


def _binary(function: Callable[[Any, Any], Any], left: Value, right: Value) -> Value:
    return lambda scope: _bounded(function(left(scope), right(scope)))


def _bounded(value: Any) -> Any:
    """Stop what would fill the memory of the phone."""
    if type(value) is int and abs(value) > _MAX_NUMBER:
        raise TemplateError("a number is too large")
    if isinstance(value, (str, list)) and len(value) > MAX_SIZE:
        raise TemplateError("a text or a list is too long")
    return value


def _attribute(value: Value, key: str | int) -> Value:
    return lambda scope: filters.pick(value(scope), key)


def _forgiving(value: Value) -> Value:
    """For ``|default(...)`` and ``is defined``: something may be missing or fail."""

    def get(scope: Scope) -> Any:
        try:
            return value(scope)
        except ToolError as exc:
            if isinstance(exc, TemplateError) and not isinstance(exc, _Missing):
                raise  # a mistake in the template
            return None

    return get


def _called(
    label: str,
    function: Callable[..., Any],
    arguments: list[Value],
    options: dict[str, Value],
    scope: Scope,
) -> Any:
    given = [value(scope) for value in arguments]
    named = {name: value(scope) for name, value in options.items()}
    try:
        return _bounded(function(*given, **named))
    except ToolError:
        raise
    except (TypeError, ValueError, ArithmeticError, LookupError) as exc:
        # The messages of Python name the function that was really called.
        text = str(exc).replace(f"{getattr(function, '__name__', '')}()", label, 1)
        raise TemplateError(text if label in text else f"{label}: {text}") from exc


def _unescape(quoted: str) -> str:
    return _ESCAPED.sub(lambda match: _ESCAPES.get(match[1], match[1]), quoted[1:-1])
