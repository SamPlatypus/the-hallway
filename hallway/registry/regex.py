r"""Regular expressions for JSON Schema, matched in predictable time.

JSON Schema uses the dialect of JavaScript (ECMA-262). Python's ``re`` differs
from it in places that matter (``$``, ``\d``, ``[^]``), and some patterns make
it run practically forever, blocking every thread of the process. Patterns
arrive with plugins and texts from a language model, so this module has a small
matcher of its own. It follows all alternatives at the same time instead of one
after the other, which makes the time proportional to the length of the text.

References to groups (``\1``) and look-behind (``(?<=x)``) are not supported,
because they do not allow this. Neither is recommended for JSON Schema.

How it works: a pattern becomes a program of simple instructions, as in Pike's
and Thompson's matchers. A *thread* is a place in the program that waits for a
character. What is left to match is a formula of threads: "or" for
alternatives, "and" and "not" for look-ahead. Reading a character turns one
formula into the next. Formulas are remembered as states together with their
successors, so after a while most characters only cost a dictionary lookup.
"""

from __future__ import annotations

import re
from bisect import bisect_right

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Iterable
    from typing import Any

    #: True, False, a thread ``(place, counters)``, ``("|", formulas)``,
    #: ``("&", formulas)`` or ``("!", formula)``.
    Formula = Any
    Counters = tuple[int, ...]

MAX_NESTING = 50
MAX_PROGRAM = 5000
#: Steps for one text, which take about a second. Only patterns with large
#: counts applied to long texts come close.
MAX_WORK = 1_000_000
#: How many states and transitions a pattern remembers.
MAX_REMEMBERED = 10_000


class PatternError(ValueError):
    """The pattern is malformed or uses something unsupported."""


class TooComplex(Exception):
    """Checking would take too long."""


def compile_pattern(pattern: str) -> Pattern:
    return Pattern(pattern)


def is_pattern(text: str) -> bool:
    """Whether ``text`` is valid ECMA-262 syntax, supported here or not."""
    try:
        _Parser(text).parse()
    except PatternError:
        return False
    return True


# -- characters ----------------------------------------------------------

_END = 0x110000


class _Characters:
    """A set of characters."""

    __slots__ = ("bounds", "categories", "negated")

    def __init__(
        self,
        ranges: Iterable[tuple[int, int]] = (),
        categories: Iterable[tuple[tuple[str, ...], bool]] = (),
        negated: bool = False,
    ) -> None:
        bounds: list[int] = []
        for low, high in sorted(ranges):
            if bounds and low <= bounds[-1]:
                bounds[-1] = max(bounds[-1], high + 1)
            else:
                bounds += (low, high + 1)
        #: Where the set starts and stops, alternately.
        self.bounds = tuple(bounds)
        #: Unicode categories that belong to it, or all others if negated.
        self.categories = tuple(categories)
        self.negated = negated

    def __contains__(self, char: str) -> bool:
        found = bisect_right(self.bounds, ord(char)) % 2 == 1
        if self.categories and not found:
            from unicodedata import category

            name = category(char)
            found = any(name.startswith(names) != other for names, other in self.categories)
        return found != self.negated

    def ranges(self) -> list[tuple[int, int]]:
        """As ranges, for including it in another set. Ignores categories."""
        edges = (0, *self.bounds, _END) if self.negated else self.bounds
        pairs = zip(edges[::2], edges[1::2])  # noqa: B905
        return [(low, high - 1) for low, high in pairs if low < high]


_ANY = _Characters(negated=True)
_DIGIT = _Characters([(0x30, 0x39)])
_WORD = _Characters([(0x30, 0x39), (0x41, 0x5A), (0x5F, 0x5F), (0x61, 0x7A)])
_SPACE = _Characters(
    [
        *((0x09, 0x0D), (0x20, 0x20), (0xA0, 0xA0), (0x1680, 0x1680), (0x2000, 0x200A)),
        *((0x2028, 0x2029), (0x202F, 0x202F), (0x205F, 0x205F), (0x3000, 0x3000)),
        (0xFEFF, 0xFEFF),
    ]
)
_NO_LINE_END = _Characters([(0x0A, 0x0A), (0x0D, 0x0D), (0x2028, 0x2029)], negated=True)
_CLASSES = {
    "d": _DIGIT,
    "w": _WORD,
    "s": _SPACE,
    "D": _Characters(_DIGIT.ranges(), negated=True),
    "W": _Characters(_WORD.ranges(), negated=True),
    "S": _Characters(_SPACE.ranges(), negated=True),
}
_CONTROL = {"t": 9, "n": 10, "v": 11, "f": 12, "r": 13, "0": 0}

_CATEGORIES = {
    "Letter": "L",
    "Uppercase_Letter": "Lu",
    "Lowercase_Letter": "Ll",
    "Titlecase_Letter": "Lt",
    "Modifier_Letter": "Lm",
    "Other_Letter": "Lo",
    "Mark": "M",
    "Combining_Mark": "M",
    "Nonspacing_Mark": "Mn",
    "Spacing_Mark": "Mc",
    "Enclosing_Mark": "Me",
    "Number": "N",
    "Decimal_Number": "Nd",
    "digit": "Nd",
    "Letter_Number": "Nl",
    "Other_Number": "No",
    "Punctuation": "P",
    "punct": "P",
    "Connector_Punctuation": "Pc",
    "Dash_Punctuation": "Pd",
    "Open_Punctuation": "Ps",
    "Close_Punctuation": "Pe",
    "Initial_Punctuation": "Pi",
    "Final_Punctuation": "Pf",
    "Other_Punctuation": "Po",
    "Symbol": "S",
    "Math_Symbol": "Sm",
    "Currency_Symbol": "Sc",
    "Modifier_Symbol": "Sk",
    "Other_Symbol": "So",
    "Separator": "Z",
    "Space_Separator": "Zs",
    "Line_Separator": "Zl",
    "Paragraph_Separator": "Zp",
    "Other": "C",
    "Control": "Cc",
    "cntrl": "Cc",
    "Format": "Cf",
    "Surrogate": "Cs",
    "Private_Use": "Co",
    "Unassigned": "Cn",
}


# -- from text to a tree -------------------------------------------------

# Nodes are tuples: ("one", characters), ("all", nodes), ("any", nodes),
# ("repeat", node, low, high), ("ahead", node, negated), ("start",),
# ("edge", negated) and ("unsupported", what).

_COUNT = re.compile(r"\{([0-9]+)(?:(,)([0-9]*))?\}")
_GROUP = re.compile(r"\((?:\?(?:[:=!]|<[=!]|<[A-Za-z_$][\w$]*>))?")
_PROPERTY = re.compile(r"\{(?:(?:General_Category|gc)=)?([A-Za-z_]+)\}")
_HEX = {
    "x": re.compile(r"([0-9A-Fa-f]{2})"),
    "u": re.compile(r"([0-9A-Fa-f]{4})|\{([0-9A-Fa-f]{1,6})\}"),
}
_LOW_SURROGATE = re.compile(r"\\u([Dd][C-Fc-f][0-9A-Fa-f]{2})")
_REFERENCE = re.compile(r"\\(?:[1-9][0-9]*|k<[A-Za-z_$][\w$]*>)")

# What people who know Python's dialect may try.
_HINTS = {
    "(?P": "write (?<name>...) without the P",
    "(?i": "there are no flags; write [Aa] to ignore the case",
    "\\Z": "use $ for the end of the text",
    "\\A": "use ^ for the start of the text",
}


class _Parser:
    def __init__(self, pattern: str) -> None:
        self.text = pattern
        self.at = 0
        self.depth = 0

    def fail(self, problem: str) -> PatternError:
        hint = next((_HINTS[key] for key in _HINTS if self.text.startswith(key, self.at)), None)
        problem += f"; {hint}" if hint else ""
        return PatternError(f"{self.text!r} is not a valid pattern: {problem}")

    def parse(self) -> Any:
        tree = self.choice()
        if self.at < len(self.text):
            raise self.fail(f"nothing to close at position {self.at}")
        return tree

    def take(self, piece: str) -> bool:
        if not self.text.startswith(piece, self.at):
            return False
        self.at += len(piece)
        return True

    def choice(self) -> Any:
        self.depth += 1
        if self.depth > MAX_NESTING:
            raise self.fail("too many nested groups")
        options = [self.sequence()]
        while self.take("|"):
            options.append(self.sequence())
        self.depth -= 1
        return options[0] if len(options) == 1 else ("any", options)

    def sequence(self) -> Any:
        items: list[Any] = []
        while self.at < len(self.text) and self.text[self.at] not in "|)":
            items.append(self.term())
        return ("all", items)

    def term(self) -> Any:
        start = self.at
        char = self.text[start]
        if self.take("^"):
            return ("start",)
        if self.take("$"):  # the same as (?![^])
            return ("ahead", ("one", _ANY), True)
        if self.take(r"\b") or self.take(r"\B"):
            return ("edge", self.text[start + 1] == "B")
        if char in "*+?" or (char == "{" and _COUNT.match(self.text, start)):
            raise self.fail(f"nothing to repeat at position {start}")
        reference = _REFERENCE.match(self.text, start)
        if reference is not None:
            self.at = reference.end()
            node: Any = ("unsupported", f"the back-reference {reference[0]}")
        elif char == "(":
            node = self.group()
            if node[0] == "ahead":
                return node
        elif char == "[":
            node = ("one", self.character_class())
        elif self.take("."):
            node = ("one", _NO_LINE_END)
        else:
            found = self.atom()
            node = ("one", _Characters([(found, found)]) if isinstance(found, int) else found)
        return self.quantifier(node)

    def quantifier(self, node: Any) -> Any:
        count = _COUNT.match(self.text, self.at)
        low, high = 0, None
        if self.take("*"):
            pass
        elif self.take("+"):
            low = 1
        elif self.take("?"):
            high = 1
        elif count is not None:
            low = int(count[1])
            high = int(count[3]) if count[3] else None if count[2] else low
            if high is not None and high < low:
                raise self.fail(f"reversed numbers in {count[0]}")
            self.at = count.end()
        else:
            return node
        self.take("?")  # "as few as possible" does not change if there is a match
        return ("repeat", node, low, high)

    def group(self) -> Any:
        match = _GROUP.match(self.text, self.at)
        start = self.at
        assert match is not None
        if self.text.startswith("?", match.end()):
            raise self.fail(f"unknown kind of group at position {start}")
        self.at = match.end()
        node = self.choice()
        if not self.take(")"):
            raise self.fail(f"the group at position {start} is not closed")
        if match[0] in ("(?=", "(?!"):
            return ("ahead", node, match[0] == "(?!")
        if match[0] in ("(?<=", "(?<!"):
            return ("unsupported", f"look-behind, {match[0]}...)")
        return node

    def atom(self) -> int | _Characters:
        """One character, or the set of an escape such as ``\\d``."""
        text, start = self.text, self.at
        self.at += 1
        if text[start] != "\\":
            return ord(text[start])
        char = text[self.at : self.at + 1]
        self.at += 1
        if char in _CLASSES:
            return _CLASSES[char]
        if char in _CONTROL and not (char == "0" and text[self.at : self.at + 1].isdigit()):
            return _CONTROL[char]
        if char in ("p", "P"):
            match = _PROPERTY.match(text, self.at)
            if match is None:
                raise self.fail(f"only general categories such as \\{char}{{L}} are supported")
            self.at = match.end()
            return self.category(match[1], char == "P")
        if char in _HEX:
            match = _HEX[char].match(text, self.at)
            if match is not None:
                self.at = match.end()
                code = int(match[match.lastindex or 1], 16)
                low = _LOW_SURROGATE.match(text, self.at)
                if 0xD800 <= code < 0xDC00 and low is not None:
                    self.at = low.end()
                    code = 0x10000 + ((code - 0xD800) << 10) + int(low[1], 16) - 0xDC00
                if code < _END:
                    return code
        elif char == "c" and text[self.at : self.at + 1].isalpha():
            self.at += 1
            return ord(text[self.at - 1]) % 32
        elif char and not char.isalnum():
            return ord(char)
        self.at = start
        raise self.fail(f"unknown escape \\{char} at position {start}")

    def category(self, name: str, negated: bool) -> _Characters:
        if name == "Any":
            return _Characters(negated=not negated)
        if name == "ASCII":
            return _Characters([(0, 127)], negated=negated)
        short = _CATEGORIES.get(name, name)
        if short in ("LC", "Cased_Letter"):
            return _Characters(categories=[(("Lu", "Ll", "Lt"), negated)])
        if short not in _CATEGORIES.values():
            raise self.fail(f"unknown general category {name}")
        return _Characters(categories=[((short,), negated)])

    def character_class(self) -> _Characters:
        start = self.at
        self.at += 1
        negated = self.take("^")
        ranges: list[tuple[int, int]] = []
        categories: list[tuple[tuple[str, ...], bool]] = []
        while not self.take("]"):
            ends = [self.class_atom(start)]
            is_range = self.text.startswith("-", self.at) and self.text[self.at + 1 :][:1] != "]"
            if is_range:
                self.at += 1
                ends.append(self.class_atom(start))
            if len(ends) == 2 and all(isinstance(end, int) for end in ends):
                low, high = ends
                if high < low:  # type: ignore[operator]
                    raise self.fail(f"reversed range in the class at position {start}")
                ranges.append((low, high))  # type: ignore[arg-type]
                continue
            if is_range:  # as in [\w-.], where the hyphen stands for itself
                ends.append(0x2D)
            for end in ends:
                if isinstance(end, int):
                    ranges.append((end, end))
                else:
                    categories += end.categories
                    ranges += [] if end.categories else end.ranges()
        return _Characters(ranges, categories, negated)

    def class_atom(self, start: int) -> int | _Characters:
        if self.at >= len(self.text):
            raise self.fail(f"the class at position {start} is not closed")
        return 8 if self.take(r"\b") else self.atom()


# -- from a tree to a program --------------------------------------------

# Instructions: ("one", characters), ("go", places), ("open",), ("loop", low,
# high, exit), ("ahead", negated, next), ("start",), ("edge", negated) and
# ("done",). Unless they name a place, the next instruction follows.

_NEVER, _SOMETIMES, _ALWAYS = 0, 1, 2


def _can_be_empty(node: Any) -> int:
    """Whether a node matches the empty text: anywhere, or in some places."""
    kind = node[0]
    if kind == "one":
        return _NEVER
    if kind == "all":
        return min((_can_be_empty(item) for item in node[1]), default=_ALWAYS)
    if kind == "any":
        return max(_can_be_empty(item) for item in node[1])
    if kind == "repeat":
        return _ALWAYS if node[2] == 0 else _can_be_empty(node[1])
    return _SOMETIMES


class _Compiler:
    def __init__(self, pattern: str) -> None:
        self.pattern = pattern
        self.program: list[Any] = []

    def emit(self, *instruction: Any) -> int:
        if len(self.program) >= MAX_PROGRAM:
            raise PatternError(f"the pattern {self.pattern[:40]!r}... is too large")
        self.program.append(instruction)
        return len(self.program) - 1

    def add(self, node: Any) -> None:
        kind = node[0]
        if kind == "all":
            for item in node[1]:
                self.add(item)
        elif kind == "any":
            fork = self.emit("go", ())
            starts, ends = [], []
            for option in node[1]:
                starts.append(len(self.program))
                self.add(option)
                ends.append(self.emit("go", ()))
            self.program[fork] = ("go", tuple(starts))
            for end in ends:
                self.program[end] = ("go", (len(self.program),))
        elif kind == "repeat":
            self.repeat(*node[1:])
        elif kind == "ahead":
            place = self.emit("ahead", node[2], 0)
            self.add(node[1])
            self.emit("done")
            self.program[place] = ("ahead", node[2], len(self.program))
        elif kind == "unsupported":
            raise PatternError(f"{self.pattern!r} uses {node[1]}, which is not supported")
        else:
            self.emit(*node)

    def repeat(self, node: Any, low: int, high: int | None) -> None:
        empty = _can_be_empty(node)
        if empty == _ALWAYS:
            low = 0  # empty rounds can make up for missing ones
        while empty == _SOMETIMES and low > 1:
            # Rounds that are empty in some places cannot simply be counted.
            self.add(node)
            low -= 1
            high = None if high is None else high - 1
        self.emit("open")
        place = self.emit("loop", low, high, 0)
        self.add(node)
        self.emit("go", (place,))
        self.program[place] = ("loop", low, high, len(self.program))


# -- running a program ---------------------------------------------------


def _combine(operator: str, parts: Iterable[Formula]) -> Formula:
    """Connect formulas with ``|`` or ``&``."""
    decisive = operator == "|"  # True decides an "or", False an "and"
    found: set[Formula] = set()
    for part in parts:
        if part is decisive:
            return decisive
        if part is not (not decisive):
            if part[0] == operator:
                found |= part[1]
            else:
                found.add(part)
    if len(found) > 1:
        return (operator, frozenset(found))
    return found.pop() if found else not decisive


def _negate(formula: Formula) -> Formula:
    if isinstance(formula, bool):
        return not formula
    return formula[1] if formula[0] == "!" else ("!", formula)


class _State(dict[str, "_State"]):
    """What is left to match, with the states that follow for each character."""

    __slots__ = ("formula", "is_final")

    def __init__(self, formula: Formula, is_final: bool) -> None:
        self.formula = formula
        #: Whether reading more cannot change anything.
        self.is_final = is_final


_NO_ROUNDS: frozenset[int] = frozenset()


class Pattern:
    """A compiled pattern."""

    def __init__(self, pattern: str) -> None:
        self.pattern = pattern
        compiler = _Compiler(pattern)
        try:
            compiler.add(("one", _WORD))
            compiler.emit("done")
            start = len(compiler.program)
            compiler.add(_Parser(pattern).parse())
            compiler.emit("done")
            self._program = compiler.program
            # A match may begin at any later character, too.
            self._later = {word: self._enter(start, (), False, word) for word in (True, False)}
            self._only_at_start = not any(self._later.values())
            self._first = self._state(self._enter(start, (), True, False))
            self._forget()
        except RecursionError:
            raise PatternError(f"the pattern {pattern[:40]!r}... is too complex") from None

    def __repr__(self) -> str:
        return f"<Pattern {self.pattern!r}>"

    def search(self, text: str) -> bool:
        """Whether the pattern matches anywhere in ``text``.

        Raises :class:`TooComplex` rather than taking very long.
        """
        state = self._first
        work = [MAX_WORK]
        try:
            for char in text:
                if state.is_final:
                    break
                following = state.get(char)
                if following is None:
                    following = self._advance(state, char, work)
                state = following
        except RecursionError:
            raise TooComplex(self.pattern) from None
        return self._at_end(state.formula)

    def _state(self, formula: Formula) -> _State:
        return _State(formula, formula is True or (formula is False and self._only_at_start))

    def _forget(self) -> None:
        self._first.clear()
        self._states = {self._first.formula: self._first}
        self._entered: dict[Any, Formula] = {}
        self._remembered = 0

    def _advance(self, state: _State, char: str, work: list[int]) -> _State:
        if self._remembered >= MAX_REMEMBERED:
            self._forget()
        word = char in _WORD
        formula = _combine("|", (self._read(state.formula, char, word, work), self._later[word]))
        following = self._states.get(formula)
        if following is None:
            following = self._states[formula] = self._state(formula)
            self._remembered += 1
        state[char] = following
        self._remembered += 1
        return following

    def _read(self, formula: Formula, char: str, word: bool, work: list[int]) -> Formula:
        """The formula that is left after reading a character."""
        if isinstance(formula, bool):
            return formula
        kind = formula[0]
        if kind == "!":
            return _negate(self._read(formula[1], char, word, work))
        if kind in ("|", "&"):
            return _combine(kind, [self._read(part, char, word, work) for part in formula[1]])
        work[0] -= 1
        if work[0] < 0:
            raise TooComplex(self.pattern)
        if char not in self._program[kind][1]:
            return False
        key = (formula, word)
        following = self._entered.get(key)
        if following is None:
            known: dict[Any, Formula] = {}
            following = self._enter(kind + 1, formula[1], False, word, _NO_ROUNDS, known)
            work[0] -= len(known)
            self._entered[key] = following
            self._remembered += 1
        return following

    def _enter(
        self,
        place: int,
        counters: Counters,
        start: bool,
        word: bool,
        rounds: frozenset[int] = _NO_ROUNDS,
        known: dict[Any, Formula] | None = None,
    ) -> Formula:
        """Follow the program from a place up to where characters are needed.

        ``start`` and ``word`` describe the position in the text: whether it is
        the start, and whether a word character is before it. ``rounds`` has
        the loops that began a round here, and ``known`` earlier results.
        """
        known = {} if known is None else known
        key = (place, counters, rounds)
        if key in known:
            return known[key]
        instruction = self._program[place]
        kind = instruction[0]

        def enter(place: int, counters: Counters, rounds: frozenset[int] = rounds) -> Formula:
            return self._enter(place, counters, start, word, rounds, known)

        formula: Formula
        if kind == "one":
            formula = (place, counters)
        elif kind == "done":
            formula = True
        elif kind == "go":
            formula = _combine("|", [enter(target, counters) for target in instruction[1]])
        elif kind == "open":
            formula = enter(place + 1, (*counters, 0))
        elif kind == "loop":
            _, low, high, leave = instruction
            count = counters[-1]
            options = [enter(leave, counters[:-1])] if count >= low else []
            # A round that read nothing must not be followed by another one.
            if place not in rounds and (high is None or count < high):
                # Without an upper limit, only the way to the lower one counts.
                count = min(count + 1, low) if high is None else count + 1
                options.append(enter(place + 1, (*counters[:-1], count), rounds | {place}))
            formula = _combine("|", options)
        elif kind == "ahead":
            _, negated, following = instruction
            ahead = self._enter(place + 1, counters, start, word, rounds)
            formula = _combine(
                "&", (_negate(ahead) if negated else ahead, enter(following, counters))
            )
        elif kind == "start":
            formula = start and enter(place + 1, counters)
        else:  # edge: exactly one of the two neighbours is a word character
            ahead = (0, ())  # the program begins with an instruction for this
            if word != instruction[1]:
                ahead = _negate(ahead)
            formula = _combine("&", (ahead, enter(place + 1, counters)))
        known[key] = formula
        return formula

    def _at_end(self, formula: Formula) -> bool:
        if isinstance(formula, bool):
            return formula
        kind = formula[0]
        if kind == "!":
            return not self._at_end(formula[1])
        if kind == "|":
            return any(self._at_end(part) for part in formula[1])
        return kind == "&" and all(self._at_end(part) for part in formula[1])
