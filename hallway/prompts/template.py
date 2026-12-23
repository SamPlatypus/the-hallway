"""The template engine: text with ``{{ values }}`` and ``{% statements %}``.

A template becomes a tree of functions once, and can then be filled in any
number of times. The language is a small part of what Jinja knows, because many
people know that already, and so do language models. On top of it there are four
statements for prompts::

    {% include "persona" %}            the text of another prompt
    {% user %}, {% assistant %}        who says what follows
    {% attach "photos/cat.jpg" %}      an image, a sound or a file
    {% step facts %} ... {% endstep %} lets a language model answer this first

Statements leave no empty lines behind: a line of which nothing remains but
statements disappears.
"""

from __future__ import annotations

import re
import time

from ..errors import CannotAsk, ToolError
from ..kit.content import shorten
from ..kit.reply import Reply, text_of
from . import filters
from .expressions import MAX_DEPTH, Parser, Scope, TemplateError, Use
from .filters import Later

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable
    from typing import Any

    from ..kit.context import Context
    from .expressions import Value

    Node = Callable[[Scope, "Writer"], None]
    Part = Callable[[str], "Template | None"]

#: Longer templates are refused.
MAX_CHARS = 200_000
_MAX_RANGE = 1000
_STEP_TOKENS = 500
#: Texts that were put in are not cut into smaller pieces than this.
_LEAST_CHARS = 200

_TAG = re.compile(r"\{[{%#]")
#: What matters while looking for the end of a tag.
_INSIDE = re.compile(r"""("(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*')|["'{}]|%\}""", re.DOTALL)
#: The end of a statement that may leave nothing of its line.
_END = re.compile(r"-?\s*end(?:if|for|set|step)\b")
_RAW = re.compile(r"\{%-?\s*raw\s*-?%\}")
_END_RAW = re.compile(r"\{%-?\s*endraw\s*-?%\}")
_BLANK_START = re.compile(r"\A(?:[ \t]*\r?\n)+")

#: The words that begin a statement, and the ones that only continue or end one.
_STATEMENTS = ("if", "for", "set", "include", "attach", "step", "user", "assistant", "raw")
_CONTINUED = {"elif": "if", "else": "if", "endif": "if", "endfor": "for", "endset": "set"}
_CONTINUED |= {"endstep": "step", "endraw": "raw"}
FUNCTIONS = ("read", "call", "prompt", "now", "range")
_STEP_OPTIONS = ("choices", "max_tokens", "system", "temperature")


class Template:
    """A text with gaps.

    ``part`` finds the texts that an ``{% include %}`` puts in place as they are,
    with the same variables. Everything else that is included is a prompt of the
    server, which only knows what it is given.
    """

    def __init__(
        self, text: str, name: str = "", *, part: Part | None = None, line: int = 1
    ) -> None:
        """``name`` and the first ``line`` appear in error messages."""
        self.name = name
        builder = _Builder(part, line)
        try:
            if len(text) > MAX_CHARS:
                raise TemplateError(f"this has more than {MAX_CHARS} characters")
            self._node = builder.build(text)
        except TemplateError as exc:
            exc.name = exc.name or name
            raise
        #: The places where it uses names that it does not define itself.
        self.uses: list[Use] = builder.uses
        #: The names that it defines itself.
        self.defines: set[str] = builder.known
        #: The functions it calls, with their first argument if that is known.
        self.calls: list[tuple[str, str | None, int]] = builder.calls
        #: The names of the steps for a language model.
        self.steps: list[str] = builder.steps

    def __repr__(self) -> str:
        return f"<Template {self.name or hex(id(self))}>"

    def needs(self) -> dict[str, bool]:
        """The names that have to be given, and whether that is so in any case."""
        found: dict[str, bool] = {}
        for use in self.uses:
            found[use.name] = found.get(use.name, False) or not use.is_guarded
        return found

    def fill(
        self,
        values: dict[str, Any],
        context: Context | None = None,
        *,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """Fill in the gaps. Returns messages in the form of the protocol.

        ``limit`` is how many characters all of them may have. If there are more,
        what was put in is shortened, but never what the template itself says.
        """
        runtime = Runtime(context, limit)
        writer = Writer()
        missing = {name: None for name, is_needed in self.needs().items() if not is_needed}
        self.run(runtime.scope({**missing, **values}), writer)
        return runtime.finish(writer)

    def render(self, /, **values: Any) -> str:
        """Fill in the gaps, for templates without a server. Returns a text."""
        return "\n\n".join(message["content"].get("text", "") for message in self.fill(values))

    def run(self, scope: Scope, writer: Writer) -> None:
        try:
            self._node(scope, writer)
        except TemplateError as exc:
            exc.name = exc.name or self.name
            raise
        except RecursionError:
            raise TemplateError("this is nested too deeply", 0, self.name) from None


class Expression:
    """A single value, such as ``{{ call("list_files").files }}``."""

    def __init__(self, text: str) -> None:
        text = text.strip()
        inside = text[2:-2] if text.startswith("{{") and text.endswith("}}") else text
        parser = Parser(FUNCTIONS)
        parser.begin(inside, 0)
        self._value = parser.expression()
        parser.end()
        self.names = {use.name for use in parser.uses}

    def __call__(self, values: dict[str, Any], context: Context | None = None) -> Any:
        return self._value(Runtime(context, None).scope(values))


# -- the result ----------------------------------------------------------


class _Inserted(str):
    """A text that was put in, so it can be shortened if there is no room for it."""

    __slots__ = ()


#: Where something is written: the number of the message, and of the piece in it.
_Place = tuple[int, int]


class Writer:
    """Collects messages while a template is being filled in."""

    __slots__ = ("_loops", "_messages", "role")

    def __init__(self) -> None:
        self.role = "user"
        #: Who says it, and pieces of text or something attached.
        self._messages: list[tuple[str, list[str] | dict[str, Any]]] = []
        #: Where the loops begin and end that are not inside of another.
        self._loops: list[tuple[_Place, _Place]] = []

    def write(self, text: str) -> None:
        if self._messages:
            role, pieces = self._messages[-1]
            if role == self.role and isinstance(pieces, list):
                pieces.append(text)
                return
        self._messages.append((self.role, [text]))

    def end_line(self, end: str) -> None:
        """Write the end of a line, unless there is nothing on it."""
        pieces: Any = self._messages[-1][1] if self._messages else None
        if isinstance(pieces, list) and self._messages[-1][0] == self.role:
            for index in range(len(pieces) - 1, -1, -1):
                before, newline, line = pieces[index].rpartition("\n")
                if line.strip():
                    pieces.append(end)
                    return
                if newline:
                    pieces[index:] = [type(pieces[index])(before + newline)]
                    return
            pieces.clear()

    def speak(self, role: str) -> None:
        """From here on, somebody else speaks. In any case, a paragraph ends."""
        self.role = role
        self._messages.append((role, []))

    def attach(self, blocks: list[dict[str, Any]]) -> None:
        for block in blocks:
            if block["type"] == "text":
                self.speak(self.role)
                self.write(_Inserted(block["text"]))
            else:
                self._messages.append((self.role, block))

    def add(self, messages: list[dict[str, Any]]) -> None:
        """Take over the messages of another prompt."""
        before = self.role
        for message in messages:
            self.speak(message["role"])
            self.attach([message["content"]])
        self.speak(before)

    def place(self) -> _Place:
        """Where the next text will be."""
        if self._messages:
            role, pieces = self._messages[-1]
            if role == self.role and isinstance(pieces, list):
                return len(self._messages) - 1, len(pieces)
        return len(self._messages), 0

    def close_loop(self, start: _Place) -> None:
        """What was written since then comes from a loop."""
        while self._loops and self._loops[-1][0] >= start:
            self._loops.pop()  # it was a loop in this one
        self._loops.append((start, self.place()))

    def text(self) -> str:
        """All that was written, as it is."""
        texts = [pieces for _, pieces in self._messages if isinstance(pieces, list)]
        return "".join(piece for pieces in texts for piece in pieces)

    def finish(self, limit: int | None = None) -> list[dict[str, Any]]:
        """The messages. Those of one speaker become one, as many models demand."""
        most = None if limit is None else self._room(limit)
        if limit is not None and most is not None and most < _LEAST_CHARS:
            # A few words of each row of a table would be of no use. But the first
            # rows are, so what a loop has written is shortened as a whole.
            self._join_loops()
            most = self._room(limit)
        found: list[dict[str, Any]] = []
        for role, content in self._messages:
            if isinstance(content, dict):
                found.append({"role": role, "content": content})
                continue
            text = "".join(_fitted(piece, most) for piece in content)
            text = _BLANK_START.sub("", text).rstrip()
            if not text:
                continue
            last = found[-1] if found else None
            if last is not None and last["role"] == role and last["content"]["type"] == "text":
                last["content"]["text"] += f"\n\n{text}"
            else:
                found.append({"role": role, "content": {"type": "text", "text": text}})
        return found

    def _room(self, limit: int) -> int | None:
        """How long a piece that was put in may be, so that everything fits.

        Short ones stay complete, and all long ones become equally long.
        """
        pieces = [p for _, content in self._messages if isinstance(content, list) for p in content]
        room = limit - sum(len(piece) for piece in pieces if not isinstance(piece, _Inserted))
        sizes = sorted(len(piece) for piece in pieces if isinstance(piece, _Inserted))
        if sum(sizes) <= room:
            return None
        for position, size in enumerate(sizes):
            share = max(0, room) // (len(sizes) - position)
            if size > share:
                return share
            room -= size
        return None

    def _join_loops(self) -> None:
        for (first, begin), (last, end) in reversed(self._loops):
            for number in range(first, min(last + 1, len(self._messages))):
                pieces = self._messages[number][1]
                if isinstance(pieces, list):
                    those = slice(
                        begin if number == first else 0, end if number == last else len(pieces)
                    )
                    pieces[those] = [_Inserted("".join(pieces[those]))]
        self._loops.clear()


def _fitted(piece: str, most: int | None) -> str:
    if most is None or not isinstance(piece, _Inserted) or len(piece) <= most:
        return piece
    end = "\n" if piece.endswith("\n") else ""  # something may follow
    return shorten(piece, max(0, most - 50), "") + end


class Runtime:
    """What a template can reach while it is being filled in."""

    def __init__(self, context: Context | None, limit: int | None) -> None:
        self._context = context
        self._limit = limit
        self._known: dict[str, Reply] = {}
        self._steps = 0
        self._later: list[str] = []
        self._now_seconds = time.time()

    def scope(self, values: dict[str, Any]) -> Scope:
        # What is given may be JSON, and can then be taken apart.
        given = {
            name: Reply(value) if type(value) is str else value for name, value in values.items()
        }
        functions = {name: getattr(self, f"_{name}") for name in FUNCTIONS}
        return Scope(given, functions, self)

    # -- functions -------------------------------------------------------

    def _use(self, label: str, method: str, name: Any, options: dict[str, Any]) -> Reply:
        """Ask the server for something, but not twice for the same."""
        if isinstance(name, Later):
            name.refuse()
        name = filters.text(name)
        if self._context is None:
            raise TemplateError(f"{label}() is only possible in a prompt of a server")
        for option, value in options.items():
            if isinstance(value, Later):
                if label != "prompt":
                    value.refuse()
                options[option] = str(value)  # the model that reads it all will know
        key = filters.text([label, name, options])
        if key not in self._known:
            self._known[key] = getattr(self._context, method)(name, **options)
        return self._known[key]

    def _read(self, uri: Any) -> Reply:
        return self._use("read", "read", uri, {})

    def _call(self, tool: Any, /, **arguments: Any) -> Reply:
        return self._use("call", "call", tool, arguments)

    def _prompt(self, name: Any, /, **arguments: Any) -> Reply:
        return self._use("prompt", "fill", name, arguments)

    def _now(self, form: str = "%A, %d %B %Y, %H:%M") -> str:
        return time.strftime(filters.text(form), time.localtime(self._now_seconds))

    def _range(self, *numbers: Any) -> list[int]:
        found = range(*(int(number) for number in numbers))
        if len(found) > _MAX_RANGE:
            raise ToolError(f"range() goes up to {_MAX_RANGE} numbers")
        return list(found)

    # -- statements ------------------------------------------------------

    def read(self, uri: str) -> Reply:
        return self._read(uri)

    def include(self, name: str, options: dict[str, Any]) -> list[dict[str, Any]]:
        return self._use("prompt", "fill", name, options).messages or []

    def step(self, name: str, writer: Writer, options: dict[str, Any]) -> Any:
        """Let a language model answer what was written."""
        self._steps += 1
        choices = options.get("choices")
        if choices is not None:
            choices = [filters.text(choice) for choice in filters.items(choices)]
            writer.write(f"\n\nAnswer with one of these: {', '.join(choices)}")
        messages = writer.finish(self._limit)
        params: dict[str, Any] = {
            "messages": [{"role": m["role"], "content": _plain(m)} for m in messages],
            "maxTokens": int(options.get("max_tokens", _STEP_TOKENS)),
        }
        if options.get("system"):
            params["systemPrompt"] = filters.text(options["system"])
        if options.get("temperature") is not None:
            params["temperature"] = float(options["temperature"])
        if choices is not None:
            params["metadata"] = {"choices": choices}
        try:
            answer = self._generate(params, name)
        except CannotAsk as exc:
            self._later.append("\n\n".join(_plain(message)["text"] for message in messages))
            return Later(self._steps, str(exc))
        return Reply(answer) if choices is None else _chosen(answer, choices, name)

    def _generate(self, params: dict[str, Any], name: str) -> str:
        context = self._context
        if context is None or not context.can_sample:
            raise CannotAsk(
                "Start the server with one, such as --model http://127.0.0.1:8080", "sampling"
            )
        context.progress(self._steps, None, f"{name} ...")
        return context.generate(params, name=f"step {self._steps}: {name}").strip()

    # -- the end ---------------------------------------------------------

    def finish(self, writer: Writer) -> list[dict[str, Any]]:
        messages = writer.finish(self._limit)
        if self._later:
            _add_steps(messages, self._later)
        return messages


def _plain(message: dict[str, Any]) -> dict[str, Any]:
    """What a model can be asked with: text, images and sounds."""
    content: dict[str, Any] = message["content"]
    if content["type"] in ("text", "image", "audio"):
        return content
    return {"type": "text", "text": text_of([content])}


def _chosen(answer: str, choices: list[str], name: str) -> str:
    """The choice that a model has made. Small ones like to explain it."""
    from ..kit.text import fold

    said = fold(answer).strip(" .\"'*`\n")
    for choice in choices:
        if fold(choice) == said:
            return choice
    words = re.findall(r"\w+", said)
    mentioned = [choice for choice in choices if fold(choice) in words or fold(choice) in said]
    if not mentioned:
        raise ToolError(
            f"the model should answer {name} with one of {', '.join(choices)}, but it said: "
            f"{answer[:200]!r}"
        )
    return min(mentioned, key=lambda choice: said.find(fold(choice)))


def _add_steps(messages: list[dict[str, Any]], steps: list[str]) -> None:
    """Without a model for the steps, the one that reads the prompt does them all."""
    text = "Work in steps.\n\n"
    text += "\n\n".join(f"Step {number}:\n{step}" for number, step in enumerate(steps, 1))
    text += "\n\nThen, as your answer:\n"
    for message in reversed(messages):
        if message["role"] == "user" and message["content"]["type"] == "text":
            message["content"]["text"] = text + message["content"]["text"]
            return
    messages.append({"role": "user", "content": {"type": "text", "text": text.rstrip()}})


# -- from text to functions ----------------------------------------------


class _Builder(Parser):
    """Builds the functions that write the parts of a template."""

    def __init__(self, part: Part | None, line: int) -> None:
        super().__init__(FUNCTIONS)
        self.line = line
        self._part = part
        self._pieces: list[tuple[str, str, int]] = []
        self._next = 0
        self._blocks = 0
        self.steps: list[str] = []

    def build(self, text: str) -> Node:
        self._pieces = list(_split(text, self.line))
        node, _ = self._body("", ())
        return node

    def _body(self, block: str, ends: tuple[str, ...]) -> tuple[Node, str]:
        """Everything up to one of the words in ``ends``, and which one it was."""
        started = self.line
        self._blocks += 1
        if self._blocks > MAX_DEPTH:
            raise self.error("this is nested too deeply")
        nodes: list[Node] = []
        while self._next < len(self._pieces):
            kind, text, line = self._pieces[self._next]
            self._next += 1
            if kind in ("text", "end"):
                nodes.append(_literal(text) if kind == "text" else _line_end(text))
                continue
            self.begin(text, line)
            if kind == "value":
                value = self.expression()
                self.end()
                nodes.append(_located(line, _output(value)))
                continue
            word = self.word()
            if word in ends:
                self._blocks -= 1
                return _sequence(nodes), word
            nodes.append(_located(line, self._statement(word)))
        if ends:
            self.line = started
            raise self.error(f"{{% {block} %}} has no {{% {ends[-1]} %}}")
        self._blocks -= 1
        return _sequence(nodes), ""

    def _statement(self, word: str) -> Node:
        if word in _STATEMENTS:
            node: Node = getattr(self, f"_{word}")()
            return node
        if word in _CONTINUED:
            raise self.error(f"{{% {word} %}} without {{% {_CONTINUED[word]} %}}")
        hint = filters.similar(word, _STATEMENTS)
        raise self.error(f"there is no statement {word!r}{hint}")

    def _if(self) -> Node:
        branches: list[tuple[Value, Node]] = []
        word = "if"
        otherwise: Node | None = None
        before = self.tested
        while word in ("if", "elif"):
            condition, names = self.condition()
            self.end()
            self.tested = self.tested | names
            body, word = self._body("if", ("elif", "else", "endif"))
            branches.append((condition, body))
        if word == "else":
            self.end()
            otherwise, _ = self._body("if", ("endif",))
        self.end()
        self.tested = before

        def run(scope: Scope, writer: Writer) -> None:
            for condition, body in branches:
                if filters.is_true(condition(scope)):
                    body(scope, writer)
                    return
            if otherwise is not None:
                otherwise(scope, writer)

        return run

    def _for(self) -> Node:
        names = [self.name()]
        while self.accept(","):
            names.append(self.name())
        self.expect("in")
        first = len(self.uses)
        values = self.loop_values()
        middle = len(self.uses)
        new = {*names, "loop"} - self.known
        self.known |= new
        wanted = self.condition()[0] if self.accept("if") else None
        self.end()
        body, word = self._body("for", ("else", "endfor"))
        self.known -= new
        otherwise: Node | None = None
        if word == "else":
            self.end()
            for use in self.uses[first:middle]:
                use.is_guarded = True  # there is something to say without it
            otherwise, _ = self._body("for", ("endfor",))
        self.end()

        def name_parts(scope: Scope, value: Any) -> None:
            scope.count()
            parts = [value] if len(names) == 1 else filters.items(value)
            if len(parts) != len(names):
                raise ToolError(f"{len(names)} names, but {len(parts)} values")
            scope.values.update(zip(names, parts))  # noqa: B905 - checked above

        def is_wanted(scope: Scope, value: Any) -> bool:
            name_parts(scope, value)
            return wanted is None or filters.is_true(wanted(scope))

        def run(scope: Scope, writer: Writer) -> None:
            found = filters.pairs(values(scope)) if len(names) > 1 else filters.items(values(scope))
            with scope.bound((*names, "loop")):
                if wanted is not None:
                    found = [value for value in found if is_wanted(scope, value)]
                start = writer.place()
                for index, value in enumerate(found):
                    name_parts(scope, value)
                    scope.values["loop"] = {
                        "index": index + 1,
                        "first": index == 0,
                        "last": index == len(found) - 1,
                        "length": len(found),
                    }
                    body(scope, writer)
                writer.close_loop(start)
            if not found and otherwise is not None:
                otherwise(scope, writer)

        return run

    def _set(self) -> Node:
        name = self.name("the name of a variable")
        if self.accept("="):
            value = self.expression()
            self.end()
            self.known.add(name)

            def assign(scope: Scope, _: Writer) -> None:
                scope.values[name] = value(scope)

            return assign
        self.end()
        body, _ = self._body("set", ("endset",))
        self.end()
        self.known.add(name)

        def capture(scope: Scope, _: Writer) -> None:
            inner = Writer()
            body(scope, inner)
            scope.values[name] = inner.text().strip("\n")

        return capture

    def _include(self) -> Node:
        name = self.text("the name of a prompt")
        given = self.options()
        line = self.line
        try:
            part = None if self._part is None else self._part(name)
        except TemplateError as exc:
            if not exc.name:
                exc.line = line  # the mistake is here, and not in another file
            raise
        if part is None:
            self.calls.append(("prompt", name, line))

            def include(scope: Scope, writer: Writer) -> None:
                values = {key: value(scope) for key, value in given.items()}
                writer.add(scope.runtime.include(name, values))

            return include
        text = part
        for use in text.uses:
            if use.name not in self.known and use.name not in given:
                is_guarded = use.is_guarded or use.name in self.tested
                self.uses.append(Use(use.name, line, is_guarded, is_included=True))
        self.known |= text.defines
        self.calls += [(function, key, line) for function, key, _ in text.calls]
        self.steps += text.steps

        def paste(scope: Scope, writer: Writer) -> None:
            values = {key: value(scope) for key, value in given.items()}
            with scope.bound(values):
                scope.values.update(values)
                text.run(scope, writer)

        return paste

    def _attach(self) -> Node:
        address = self.peek_text()
        value = self.expression()
        self.end()
        if address is not None:
            self.calls.append(("read", address, self.line))

        def attach(scope: Scope, writer: Writer) -> None:
            found = value(scope)
            # An address, or something that was read already.
            is_read = isinstance(found, Reply) and any(b["type"] != "text" for b in found.blocks)
            if not is_read:
                found = scope.runtime.read(filters.text(found))
            writer.attach(found.blocks)

        return attach

    def _step(self) -> Node:
        name = self.name("a name for the answer")
        given = self.options()
        for option in given:
            if option not in _STEP_OPTIONS:
                hint = filters.similar(option, _STEP_OPTIONS)
                raise self.error(f"a step has no option {option}{hint}")
        body, _ = self._body("step", ("endstep",))
        self.end()
        self.known.add(name)
        self.steps.append(name)

        def ask(scope: Scope, _: Writer) -> None:
            inner = Writer()
            body(scope, inner)
            options = {key: value(scope) for key, value in given.items()}
            scope.values[name] = scope.runtime.step(name, inner, options)

        return ask

    def _user(self) -> Node:
        self.end()
        return lambda _, writer: writer.speak("user")

    def _assistant(self) -> Node:
        self.end()
        return lambda _, writer: writer.speak("assistant")


def _split(text: str, line: int) -> Any:
    """Take a template apart: ``(kind, text, line)``.

    The kinds are ``text``, ``value``, ``tag``, and ``end`` for the end of a line
    of which statements may have left nothing.
    """
    position = 0  # everything before it has been dealt with
    counted = 0
    trims = False  # whether the space that follows is to be removed

    def cut(end: int) -> str:
        piece = text[position:end]
        return piece.lstrip() if trims else piece

    while True:
        match = _TAG.search(text, position)
        if match is None:
            break
        start = match.start()
        line += text.count("\n", counted, start)
        counted = start
        kind = text[start + 1]
        raw = _RAW.match(text, start)
        if raw is not None:
            end_raw = _END_RAW.search(text, raw.end())
            if end_raw is None:
                raise TemplateError("{% raw %} has no {% endraw %}", line)
            yield "text", cut(start), line
            yield "text", text[raw.end() : end_raw.start()], line
            position, trims = end_raw.end(), False
            continue
        inside, end = _inside(text, start, kind, line)
        before = cut(start)
        if inside.startswith("-"):
            inside, before = inside[1:], before.rstrip()
        trims = inside.endswith("-")
        if trims:
            inside = inside[:-1]
        rest = ""
        if kind != "{" and not trims:
            line_start = text.rfind("\n", 0, start) + 1
            line_end = text.find("\n", end)
            line_end = len(text) if line_end < 0 else line_end + 1
            if not text[end:line_end].strip():
                if not text[line_start:start].strip():
                    before = before.rstrip(" \t")  # there is nothing else on this line
                    end = line_end
                elif kind == "%" and _END.match(inside):
                    rest = text[end:line_end]
                    end = line_end
        yield "text", before, line
        if kind != "#":
            yield "value" if kind == "{" else "tag", inside, line
        if rest:
            yield "end", rest, line
        position = end
    yield "text", cut(len(text)), line


def _inside(text: str, start: int, kind: str, line: int) -> tuple[str, int]:
    """What a tag contains, and where it ends."""
    opening = text[start : start + 2]
    if kind == "#":
        end = text.find("#}", start + 2)
        if end < 0:
            raise TemplateError("{# has no #}", line)
        return text[start + 2 : end], end + 2
    depth = 0
    for match in _INSIDE.finditer(text, start + 2):
        sign = match[0]
        if match[1] is not None:
            continue  # a text in quotation marks
        if sign in "\"'":
            break
        if sign == "%}":
            if kind == "%":
                return text[start + 2 : match.start()], match.end()
        elif sign == "{":
            depth += 1
        elif depth:
            depth -= 1
        elif kind == "{":
            if text.startswith("}}", match.start()):
                return text[start + 2 : match.start()], match.start() + 2
            break
    closing = "}}" if kind == "{" else "%}"
    near = text[start : start + 30].split("\n")[0]
    raise TemplateError(
        f"{near!r} has no {closing}. For a text that contains {opening}, write "
        "{% raw %}...{% endraw %} around it",
        line,
    )


def _literal(text: str) -> Node:
    return lambda _, writer: writer.write(text)


def _line_end(text: str) -> Node:
    return lambda _, writer: writer.end_line(text)


def _output(value: Value) -> Node:
    def write(scope: Scope, writer: Writer) -> None:
        found = value(scope)
        if isinstance(found, Reply) and not found and found.blocks:
            kind = found.blocks[0]["type"]
            if kind != "text":
                raise ToolError(f"this is no text, but of the type {kind}; use {{% attach ... %}}")
        written = filters.text(found)
        if isinstance(found, Reply):
            # The line ends in the template. Another end would leave an empty line.
            written = written.rstrip("\r\n")
        writer.write(_Inserted(written))

    return write


def _sequence(nodes: list[Node]) -> Node:
    if len(nodes) == 1:
        return nodes[0]

    def run(scope: Scope, writer: Writer) -> None:
        for node in nodes:
            node(scope, writer)

    return run


def _located(line: int, node: Node) -> Node:
    """Say where something went wrong."""

    def run(scope: Scope, writer: Writer) -> None:
        try:
            node(scope, writer)
        except CannotAsk:
            raise  # the protocol has an error of its own for this
        except TemplateError as exc:
            exc.line = exc.line or line
            raise
        except ToolError as exc:
            raise TemplateError(str(exc), line) from exc

    return run
