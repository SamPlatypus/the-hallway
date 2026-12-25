"""How a model learns about tools, and how it writes that it wants to use one.

Some models were trained for tools. Their chat template describes them, and the
server of the model reads the calls: :class:`Native`. The template of Gemma 3
drops tools without a word, although the model can deal with them if somebody
explains how. That is what :class:`Written` does, with nothing but messages.
"""

from __future__ import annotations

import json

from ..kit.content import clean
from .grammar import Rules, literal

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Sequence
    from typing import Any

    Message = dict[str, Any]
    Tool = dict[str, Any]

#: What stands before and after a call, and around its result. The template for
#: llama-server (gemma3.jinja) writes the same, and a test compares the two.
CALL, RESULT, END = "```tool_call\n", "```tool_output\n", "\n```"
#: A model that has written this much of :data:`CALL` wants to use a tool. Small
#: ones often get the rest wrong, so the grammar does not leave them the choice.
_START = "```tool"
#: Next to a picture, Gemma 3 leaves out the signs in front of it.
_NAKED = CALL.lstrip("`")
#: What a call begins with if a model forgets the line before.
_BARE = '{"name": "'
_HOW = """To use a tool, write nothing but the call, like this:
```tool_call
{"name": "calculate", "arguments": {"expression": "2 + 3"}}
```
You then get its result, and can answer or use another tool."""
#: What the model seems to have said after it has heard about the tools. This way
#: they have a turn of their own. llama-server can go back to the beginning of a
#: question, but not to a place in the middle of it. So with every new
#: conversation the model would have to read about the tools again.
AGREED = "OK."
_TYPES = {
    "string": "str",
    "integer": "int",
    "number": "float",
    "boolean": "bool",
    "null": "None",
    "array": "list",
    "object": "dict",
}


class Call:
    """A model wants to use a tool."""

    __slots__ = ("arguments", "id", "name")

    def __init__(self, name: str, arguments: dict[str, Any], id: str = "") -> None:
        self.name = name
        self.arguments = arguments
        self.id = id

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Call) and self._parts() == other._parts()

    def __hash__(self) -> int:
        return hash(self.name)

    def _parts(self) -> tuple[str, dict[str, Any]]:
        return self.name, self.arguments

    def __str__(self) -> str:
        """For people: ``read_file(path="notes/todo.md")``."""
        given = (
            f"{name}={json.dumps(value, ensure_ascii=False)}"
            for name, value in self.arguments.items()
        )
        return f"{self.name}({', '.join(given)})"

    __repr__ = __str__

    def to_dict(self) -> dict[str, Any]:
        """The way a message contains it in the protocol of OpenAI."""
        arguments = json.dumps(self.arguments, ensure_ascii=False)
        function = {"name": self.name, "arguments": arguments}
        return {"id": self.id, "type": "function", "function": function}


def calls_of(message: Message) -> list[Call]:
    """The calls in a message of the protocol of OpenAI."""
    found = []
    for call in message.get("tool_calls") or ():
        function = call.get("function") or {}
        arguments = function.get("arguments") or {}
        if isinstance(arguments, str):
            arguments = _parsed(arguments)
        name = str(function.get("name") or "")
        found.append(Call(name, arguments if isinstance(arguments, dict) else {}, call.get("id")))
    return found


def _parsed(text: str) -> Any:
    try:
        return json.loads(text)
    except ValueError:
        return None


class Reading:
    """Takes in what a model writes, and tells its text from its calls."""

    def __init__(self) -> None:
        self.text = ""
        self.calls: list[Call] = []
        #: Why the model has stopped: ``stop``, ``length``, or ``tool_calls``.
        self.reason: str | None = None
        #: How many tokens the model had in front of it, and how many it has written.
        self.read = self.written = 0
        #: Whether the rest of what the model writes does not matter.
        self.is_complete = False

    def take(self, event: dict[str, Any]) -> str:
        """Take in one piece of the answer. Returns the text that is new."""
        new = ""
        for choice in event.get("choices") or ():
            delta = choice.get("delta") or {}
            new += self._take(delta)
            self.reason = choice.get("finish_reason") or self.reason
        usage = event.get("usage")
        timings = event.get("timings")
        if usage:
            self.read = usage.get("prompt_tokens") or 0
            self.written = usage.get("completion_tokens") or 0
        elif timings:
            self.read = int(timings.get("cache_n") or 0) + int(timings.get("prompt_n") or 0)
            self.written = int(timings.get("predicted_n") or 0)
        return new

    def _take(self, delta: dict[str, Any]) -> str:
        piece = delta.get("content") or ""
        self.text += piece
        return piece

    def finish(self) -> str:
        """The answer is complete. Returns the text that was held back."""
        return ""


class Native:
    """For models whose chat template knows tools."""

    def request(
        self,
        opening: str,
        tools: Sequence[Tool],
        messages: Iterable[Message],
        *,
        situation: str = "",
        rules: str = "",
        may_call: bool = True,
    ) -> dict[str, Any]:
        """What to send to the model.

        ``opening`` is always the same, ``situation`` differs from one
        conversation to the next, and ``rules`` are about the tools.
        """
        parts = [opening, rules] if tools else [opening]
        cleaned = [{**each, "content": _clean(each.get("content"))} for each in messages]
        noted = _with_note(cleaned, situation)
        found: dict[str, Any] = {"messages": [*_opening(parts), *noted]}
        if tools:
            # Without them, the model would have to read everything again.
            found["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": tool["name"],
                        "description": tool.get("description", ""),
                        "parameters": tool["inputSchema"],
                    },
                }
                for tool in tools
            ]
            # Small models do not find an end if they may write several calls at once.
            found["parallel_tool_calls"] = False
            if not may_call:
                found["tool_choice"] = "none"
        return found

    def reading(self) -> Reading:
        return _NativeReading()


class _NativeReading(Reading):
    def __init__(self) -> None:
        super().__init__()
        self._parts: dict[int, list[str]] = {}

    def _take(self, delta: dict[str, Any]) -> str:
        for piece in delta.get("tool_calls") or ():
            function = piece.get("function") or {}
            parts = self._parts.setdefault(piece.get("index") or 0, ["", "", ""])
            parts[0] = piece.get("id") or parts[0]
            parts[1] += function.get("name") or ""
            parts[2] += function.get("arguments") or ""
        return super()._take(delta)

    def finish(self) -> str:
        for _, (id, name, text) in sorted(self._parts.items()):
            arguments = _parsed(text) if text.strip() else {}
            self.calls.append(Call(name, arguments if isinstance(arguments, dict) else {}, id))
        self._parts = {}
        return ""


class Written:
    """For models that have to be told how to use tools.

    Tools look like Python functions, which such models have seen by the
    million, and take half the room of their JSON schemas. Calls are JSON,
    because that can hold any value. A grammar keeps the model to it.
    """

    def request(
        self,
        opening: str,
        tools: Sequence[Tool],
        messages: Iterable[Message],
        *,
        situation: str = "",
        rules: str = "",
        may_call: bool = True,
    ) -> dict[str, Any]:
        """What to send to the model. See :meth:`Native.request`."""
        if not tools:
            return {"messages": [*_opening([opening]), *_plain(_with_note(messages, situation))]}
        # The rules come twice. If they only stand next to the tools, small models
        # forget them and use a tool for everything. With them in both places,
        # Gemma 3 has chosen best among the six ways that were compared.
        note = "\n".join(filter(None, [situation, rules]))
        turns = [*self.beginning(opening, tools, rules), *_with_note(messages, note)]
        return {"messages": [*_plain(turns)], "grammar": grammar(tools, may_call=may_call)}

    def beginning(self, opening: str, tools: Sequence[Tool], rules: str) -> list[Message]:
        """What all conversations have in common."""
        first = clean("\n".join(filter(None, [opening, instructions(tools), rules])))
        return [{"role": "user", "content": first}, {"role": "assistant", "content": AGREED}]

    def reading(self) -> Reading:
        return _WrittenReading()


def instructions(tools: Iterable[Tool]) -> str:
    """Explain the tools and how to use them."""
    described = "\n".join(describe(tool) for tool in tools)
    return f"You can use these tools:\n```python\n{described}\n```\n{_HOW}"


def describe(tool: Tool) -> str:
    """A tool as a function in Python."""
    schema = tool["inputSchema"]
    required = schema.get("required") or ()
    parameters = []
    notes = [clean(tool.get("description") or "").strip()]
    for name, value in (schema.get("properties") or {}).items():
        about = value if isinstance(value, dict) else {}
        text = f"{name}: {_type(about)}"
        if name not in required:
            text += f" = {_python(about.get('default'))}"
        parameters.append(text)
        if about.get("description"):
            notes.append(f"{name}: {clean(about['description']).strip()}")
    lines = "\n".join(notes).replace("\n", "\n    ")
    return f'def {tool["name"]}({", ".join(parameters)}):\n    """{lines}"""'


def _type(schema: dict[str, Any]) -> str:
    """A schema in the way of Python, as far as that helps."""
    values = [schema["const"]] if "const" in schema else schema.get("enum")
    if values:
        return f"Literal[{', '.join(_python(value) for value in values)}]"
    for word in ("anyOf", "oneOf"):
        if schema.get(word):
            names = [_type(choice) for choice in schema[word] if isinstance(choice, dict)]
            return " | ".join(dict.fromkeys(names)) or "Any"
    kind = schema.get("type")
    if isinstance(kind, list):
        return " | ".join(_TYPES.get(name, "Any") for name in kind) or "Any"
    if kind == "array" and isinstance(schema.get("items"), dict):
        return f"list[{_type(schema['items'])}]"
    return _TYPES.get(kind or "", "Any")


def _python(value: Any) -> str:
    if value is None or isinstance(value, bool):
        return str(value)
    return json.dumps(value, ensure_ascii=False)


def grammar(tools: Iterable[Tool], *, may_call: bool = True) -> str:
    """What the model may write: a call, or some text and then maybe a call."""
    rules = Rules()
    if not may_call:
        return rules.write(rules.text({_START: None, _NAKED: None}, never="{"))
    ways = []
    for tool in tools:
        start = f'{{"name": {json.dumps(tool["name"], ensure_ascii=False)}, "arguments": '
        ways.append(f"{literal(start)} {rules.value(tool['inputSchema'], tool['name'])}")
    call = rules.add("call", f"({' | '.join(ways)}) {literal('}')}")
    fenced = rules.add("fenced", f"{literal(CALL.removeprefix(_START))} {call} {literal(END)}")
    naked = rules.add("naked", f"{call} ({literal(END)})?")
    text = rules.text({_START: fenced, _NAKED: naked}, never="{")
    return rules.write(f"{call} | {text}")


def write_call(call: Call) -> str:
    """A call in the form that the model has to use."""
    name = json.dumps(call.name, ensure_ascii=False)
    arguments = json.dumps(call.arguments, ensure_ascii=False)
    return f'{CALL}{{"name": {name}, "arguments": {arguments}}}{END}'


def _opening(parts: Iterable[str]) -> list[Message]:
    text = "\n".join(filter(None, parts))
    return [{"role": "system", "content": clean(text)}] if text else []


def _with_note(messages: Iterable[Message], note: str) -> Iterator[Message]:
    """Put a text in front of the first question."""
    note = clean(note)
    for message in messages:
        if note and message["role"] == "user":
            yield {**message, "content": _join(note, message.get("content") or "")}
            note = ""
        else:
            yield message
    if note:
        yield {"role": "user", "content": note}


def _plain(messages: Iterable[Message]) -> Iterator[Message]:
    """Turn calls and results into text. Many templates insist on taking turns."""
    last: Message | None = None
    for message in messages:
        role, content = message["role"], _clean(message.get("content")) or ""
        if role == "tool":
            role = "user"
            content = _around(RESULT, content, END)
        else:
            calls = [write_call(call) for call in calls_of(message)]
            if calls:
                before = content.strip() if isinstance(content, str) else ""
                content = "\n".join(filter(None, [before, *calls]))
        if last is not None and last["role"] == role:
            last["content"] = _join(last["content"], content)
            continue
        if last is not None:
            yield last
        last = {"role": role, "content": content}
    if last is not None:
        yield last


def _clean(content: Any) -> Any:
    """Nothing in a message can pretend to be the end of it."""
    if isinstance(content, str):
        return clean(content)
    if isinstance(content, list):
        return [
            {**piece, "text": clean(piece["text"])} if piece.get("type") == "text" else piece
            for piece in content
        ]
    return content


def _around(before: str, content: Any, after: str) -> Any:
    """Put a text around the text of a message, which may also contain images."""
    if isinstance(content, str):
        return f"{before}{content}{after}"
    texts = [piece["text"] for piece in content if piece.get("type") == "text"]
    others = [piece for piece in content if piece.get("type") != "text"]
    text = "\n".join(texts) or "[an image]"
    return [{"type": "text", "text": f"{before}{text}{after}"}, *others]


def _join(first: Any, second: Any) -> Any:
    if isinstance(first, str) and isinstance(second, str):
        return f"{first.strip()}\n\n{second.strip()}"
    return [*_pieces(first), *_pieces(second)]


def _pieces(content: Any) -> list[dict[str, Any]]:
    return [{"type": "text", "text": content}] if isinstance(content, str) else content


class _WrittenReading(Reading):
    """Finds the call in the text while it is being written."""

    def __init__(self) -> None:
        super().__init__()
        self._all = ""
        self._shown = 0

    def _take(self, delta: dict[str, Any]) -> str:
        self._all += delta.get("content") or ""
        at = self._first(_START, _NAKED, _BARE)
        if at >= 0:
            # After an answer, a call without its first line is an afterthought.
            self.is_complete = self._all.startswith(_BARE, at) and bool(self._all[:at].strip())
            return self._show(at)
        # The end may be the beginning of a call. Then wait and see.
        end = len(self._all)
        held = [
            size
            for start in (_START, _NAKED, _BARE)
            for size in range(1, len(start))
            if self._all.endswith(start[:size])
        ]
        return self._show(end - max(held, default=0))

    def _first(self, *starts: str) -> int:
        """Where the first of these begins, or -1."""
        return min((at for start in starts if (at := self._all.find(start)) >= 0), default=-1)

    def _show(self, end: int) -> str:
        new = self._all[self._shown : end]
        self._shown = max(self._shown, end)
        self.text += new
        return new

    def finish(self) -> str:
        if self.is_complete:
            self.text = self.text.rstrip()
            self.reason = "stop"
            return ""
        at = self._first(_START, _NAKED)
        if at < 0 and not self._all.lstrip().startswith(_BARE):
            return self._show(len(self._all))
        self.text = self._all[: max(at, 0)].strip()
        value = _first_object(self._all[max(at, 0) :])
        if isinstance(value, dict) and isinstance(value.get("name"), str):
            arguments = value.get("arguments", value.get("parameters"))
            call = Call(value["name"], arguments if isinstance(arguments, dict) else {})
            self.calls.append(call)
            self.reason = "tool_calls"
        return ""


def _first_object(text: str) -> Any:
    """The JSON in a call, whatever a server without grammars has let through around it."""
    try:
        return json.JSONDecoder().raw_decode(text, text.index("{"))[0]
    except ValueError:
        return None
