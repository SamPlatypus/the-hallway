"""The loop between a language model and the tools of a server.

The model answers, or asks for a tool. Then the tool runs, the model gets the
result, and answers or asks for the next one. Around this simple idea there is
what makes it work with a small model on a phone:

* It hears which files there are, because it would not think of looking.
* A call that it repeats is not carried out again, unless something has changed
  since. It has to answer instead. Its answers also have a limit, because a small
  model sometimes does not find an end.
* It looks at every picture only once, since that takes longer than anything else.
* Old questions are forgotten when its memory is full, several at once, since it
  has to read everything again each time the beginning changes.
* Nothing at the beginning changes otherwise. What it has read, it need not read
  again, and on a phone that is the slowest part. So what is always the same comes
  first (who it is, the tools), and what is not (the date, the files) comes later.
"""

from __future__ import annotations

import json
import os
import queue
import threading
import time
from contextlib import closing

from ..device.model import TooLong
from ..errors import CannotAsk, HallwayError, RpcError, ToolError
from ..kit.content import clean, shorten
from ..server.cancel import CancelToken
from .form import Call, Native, Written
from .kept import WORTH_SECONDS

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterable, Iterator, Sequence
    from typing import Any

    from ..client import Client
    from ..device.model import LocalModel
    from .form import Message, Reading, Tool
    from .kept import Kept

    #: Whether a tool may do what the model wants. A text says why not.
    Confirm = Callable[[Call, Tool], bool | str]

#: The kinds of steps.
READING, THOUGHT, TEXT, CALL = "reading", "thought", "text", "call"
PROGRESS, RESULT, END = "progress", "result", "end"

INTRODUCTION = "You are a helpful assistant on the user's phone."
#: Each word of this was tried with several models. Without "directly, without a tool" they
#: use one for everything, and without the examples they say that they have no access.
_RULES = """Rules:
- Small talk, general knowledge such as history or cooking, translations, ideas and texts such \
as an email: answer directly, without a tool.
- Questions about the user, such as appointments, plans, lists, notes and data, about the phone, \
the current time or a calculation: use the tool that fits. You have access to all of this, so \
never guess.
- If you do not know in which file something is, look for it with a tool. Do not ask the user \
for a path.
- After the result has arrived, answer the question with it in one or two sentences."""

#: What the model hears from the user when a tool did not do what it should. Small models
#: overlook that in the result itself, and say that it has worked.
_FAILED = (
    "{} has failed. Read what it says, and correct it, or use another tool. If nothing is left to "
    "try, tell me in one sentence that it did not work, and why."
)
_GIVE_UP = "{} has failed. Tell me in one sentence that it did not work, and why."

#: What the model finds as the result if the user has said no, and what the user hears.
NOT_WANTED = "The user does not want this. Nothing was done."
_NOT_DONE = "OK, I have not done that."

#: Stands behind the pictures of a question. Otherwise a small model looks for them
#: among the files, and opens the same one again, or a similar one.
_SEEN = "You see {} already, so do not open {} with read_file."

MAX_ROUNDS = 8
#: How long an answer may be. A phone needs minutes to write that much.
MAX_ANSWER_TOKENS = 2000
#: How much of the context a result may fill, and how much stays free for the answer.
_RESULT_SHARE = 0.3
_MIN_RESULT = 800
_ANSWER_SHARE = 0.2
_FREE_TOKENS = 1500
#: Few models can remember less than this. It is only used if a server does not say.
_USUAL_CONTEXT = 4096
#: A careful guess, which is corrected as soon as a conversation does not fit.
_BYTES_PER_TOKEN = 3.3
_IMAGE_BYTES = 1000
#: How many files the model hears about.
_MAX_FILES = 40
#: Of how many conversations it is known how they began.
_MAX_SITUATIONS = 16
#: A tool may take long, and may ask the user. The server knows better when to give up.
_TOOL_SECONDS = 3600.0


class Step:
    """Something that happens on the way to the answer. ``kind`` says what:

    ``reading``
        The model reads. ``done`` of ``total`` tokens are finished.
    ``thought``
        The model thinks before it answers. The next piece of that is ``text``.
    ``text``
        The next piece of the answer is ``text``.
    ``call``
        The model uses a tool: ``call.name`` with ``call.arguments``.
    ``progress``
        The tool of ``call`` reports how far it is: ``done``, ``total``, ``text``.
    ``result``
        The tool of ``call`` is finished. ``text`` is what the model gets, and
        ``failed`` says whether that is an error.
    ``end``
        The answer is complete, or cut off if ``text`` is ``length``.
    """

    __slots__ = ("call", "done", "failed", "kind", "text", "total")

    def __init__(
        self,
        kind: str,
        text: str = "",
        *,
        call: Call | None = None,
        done: float = 0,
        total: float | None = None,
        failed: bool = False,
    ) -> None:
        self.kind = kind
        self.text = text
        self.call = call
        self.done = done
        self.total = total
        self.failed = failed

    def __repr__(self) -> str:
        return f"<Step {self.kind} {self.call or ''}{self.text[:60]!r}>"


class Agent:
    """Lets a model answer with the tools of a server.

    ``client`` is connected to the server. ``system`` tells the model who it is.
    ``only`` are the names of the tools that it may use. ``confirm`` is asked
    before a tool changes something. ``options`` are more settings for the model,
    such as ``temperature``. ``others`` are tools that somebody else carries out:
    if the model wants to use one, the answer ends with the call. With ``kept``, the
    model has to read about the tools only once, and not again after every start of
    llama-server, or whenever somebody else has used it.

    ::

        with app, app.client() as client:
            agent = Agent(LocalModel(), client)
            print(agent.ask("How full is my battery?"))
    """

    def __init__(
        self,
        model: LocalModel,
        client: Client,
        *,
        system: str = "",
        only: Iterable[str] | None = None,
        confirm: Confirm | None = None,
        max_rounds: int = MAX_ROUNDS,
        options: dict[str, Any] | None = None,
        others: Sequence[Tool] = (),
        kept: Kept | None = None,
        situations: dict[tuple[str, ...], str] | None = None,
    ) -> None:
        self.model = model
        self.client = client
        self.system = system or INTRODUCTION
        self.only = None if only is None else set(only)
        self.confirm = confirm
        self.max_rounds = max_rounds
        self.options = {
            "temperature": 0.3,
            "max_tokens": MAX_ANSWER_TOKENS,
            **(options or {}),
        }
        self.others = list(others)
        #: How many tokens the model has read for the last answer, and written.
        self.usage = (0, 0)
        #: What was said with :meth:`ask`.
        self.messages: list[Message] = []
        self._facts: dict[str, Any] | None = None
        self._situations = {} if situations is None else situations
        self._form: Native | Written = Written()
        self._kept = kept
        #: What is the same in every conversation, and for which tools that is so.
        self._known: tuple[Any, str] = (None, "")
        #: The part of the conversation that the model has in its memory.
        self._recent: Sequence[Message] = ()
        self._bytes_per_token = _BYTES_PER_TOKEN

    # -- what the model hears first ---------------------------------------

    def facts(self) -> dict[str, Any]:
        """What the server of the model says about it. See ``LocalModel.about``."""
        if self._facts is None:
            self._facts = facts = self.model.about()
            # With our own template it reads the same either way, but only our own
            # grammar keeps a small model to the names of tools that exist.
            if facts.get("tools") and not facts.get("ours"):
                self._form = Native(strict=bool(facts.get("strict")))
        return self._facts

    def tools(self) -> list[Tool]:
        """The tools that the model may use."""
        found = self.client.list_tools() if self.only != set() else []
        names = {tool["name"] for tool in self.others}
        found = [tool for tool in found if self.only is None or tool["name"] in self.only]
        return [*(tool for tool in found if tool["name"] not in names), *self.others]

    def opening(self) -> str:
        """What the model hears first in every conversation. The tools come after that."""
        return "\n".join(filter(None, [self.system, self.client.instructions]))

    def _situation(self, tools: Sequence[Tool], messages: Sequence[Message]) -> str:
        """What :meth:`situation` said when this conversation began.

        A new list of files would mean that the model has to read the whole
        conversation again. So it hears about new files only from tools.
        """
        first = next((m.get("content") for m in messages if m["role"] == "user"), "")
        key = (time.strftime("%x"), json.dumps(first), *(tool["name"] for tool in tools))
        known = self._situations.get(key)
        if known is None:
            while len(self._situations) >= _MAX_SITUATIONS:
                self._situations.pop(next(iter(self._situations)))
            self._situations[key] = known = self.situation(tools)
        return known

    def situation(self, tools: Sequence[Tool]) -> str:
        """What the model hears before the first question."""
        parts = [f"Today is {time.strftime('%A, %B %d, %Y')}."]
        if any(tool["name"] == "read_file" for tool in tools):
            # Small models ask for the path of a file instead of looking for it.
            files = self._files()
            if files:
                parts.append(f"The user has these files: {files}")
            if files and self.facts().get("images"):
                # Told to use it, a small model looked at a picture whatever the question was.
                parts.append("read_file also shows you pictures.")
        return "\n".join(parts)

    def _files(self) -> str:
        """The names of the files that changed last."""
        try:
            found = self.client.list_resources()
        except HallwayError:
            return ""
        files = [
            each
            for each in found
            if each["uri"].startswith("file:") and each.get("mimeType") != "inode/directory"
        ]
        files.sort(key=lambda file: str((file.get("annotations") or {}).get("lastModified")))
        names = sorted(file["name"] for file in files[-_MAX_FILES:])
        more = f", and {len(files) - len(names)} more" if len(files) > len(names) else ""
        return ", ".join(names) + more

    def prepare(self, *, cancel: CancelToken | None = None) -> Generator[Step]:
        """Let the model read what comes before every question.

        That takes longer than the answer on many phones. It can happen while the
        user is still typing. The steps say how far it is.
        """
        yield from self.recall(cancel=cancel)
        self.facts()
        question: Message = {"role": "user", "content": "Hello"}
        yield from _progress(self._chat(self.tools(), [question], True, cancel, max_tokens=1))

    def recall(self, *, cancel: CancelToken | None = None) -> Generator[Step]:
        """Let the model know what is the same in every conversation, if this has ``kept``.

        It comes from a file, or the model reads it and there is a file afterwards.
        """
        self.facts()
        beginning = self._beginning(self.tools())
        if self._kept is None or not beginning or self._kept.recall(beginning):
            return
        started = time.monotonic()
        request = {"prompt": beginning, "n_predict": 0, "id_slot": 0}
        yield from _progress(self.model.stream("/completion", request, cancel=cancel))
        if time.monotonic() - started < WORTH_SECONDS or not self._kept.keep(beginning):
            self._kept.note(beginning)

    def _beginning(self, tools: Sequence[Tool]) -> str:
        """What is the same in every conversation, as the model reads it.

        Empty if it is not needed, or if this is not llama-server.
        """
        about = (self.opening(), tools, self.model.thinks)
        if self._kept is None or self._known[0] == about:
            return self._known[1]
        texts = []
        for word in ("Anything", "Something else"):
            question: Message = {"role": "user", "content": word}
            request = self._form.request(about[0], tools, [question], situation=word, rules=_RULES)
            request = self.model.usual({**self.options, **request})
            try:
                answer = self.model.post("/apply-template", request)
            except ToolError:
                return ""
            texts.append(str(answer.get("prompt", "")))
        self._known = (about, os.path.commonprefix(texts))
        return self._known[1]

    # -- answering --------------------------------------------------------

    def ask(self, question: str, *, cancel: CancelToken | None = None) -> str:
        """Ask something, and wait for the whole answer. It remembers what was said."""
        self.messages.append({"role": "user", "content": question})
        steps = self.run(self.messages, cancel=cancel)
        return "".join(step.text for step in steps if step.kind == TEXT)

    def run(self, messages: list[Message], *, cancel: CancelToken | None = None) -> Generator[Step]:
        """Answer the last of the ``messages``, step by step.

        They are in the form of OpenAI: each has a ``role`` and ``content``. What
        the model says and what the tools return is added to them. Raises
        :class:`~hallway.errors.ToolError` if the model cannot answer.

        Its ``close()`` ends the answer, and so does ``cancel`` from another thread.
        """
        self.facts()
        tools = self.tools()
        by_name = {tool["name"]: tool for tool in tools}
        others = {tool["name"] for tool in self.others}
        rounds = 0
        known: list[Call] = []  # whose results have not changed since
        before = ""
        read = written = 0
        was_silent = False
        while True:
            may_call = rounds < self.max_rounds
            if not may_call:
                _give_up(messages)
            reading = self._form.reading()
            # Without "closing", the model would go on until Python tidies up.
            with closing(self._chat(tools, messages, may_call, cancel)) as events:
                for event in events:
                    progress = event.get("prompt_progress")
                    if progress:
                        yield _reading(progress)
                    thought = _thought_in(event)
                    if thought:
                        yield Step(THOUGHT, thought)
                    text = reading.take(event)
                    if text:
                        yield Step(TEXT, before + text)
                        before = ""
                    if reading.is_complete:
                        break
            text = reading.finish()
            if text:
                yield Step(TEXT, before + text)
                before = ""
            if reading.text:
                before = "\n\n"  # if it goes on after a tool
            read, written = reading.read, written + reading.written
            self.usage = (read, written)
            if reading.reason is None:
                raise ToolError("The language model has stopped in the middle of its answer.")
            if reading.is_cut and may_call:
                raise ToolError(
                    "The language model has begun to use a tool, but did not finish the call, "
                    "so it was not carried out. Ask for less at once."
                )
            wanted = reading.calls if may_call else []
            calls = [call for i, call in enumerate(wanted) if call not in known + wanted[:i]]
            if wanted and not calls:
                # It would go on like this. Without this call in its memory, and
                # without another tool, it says what it knows.
                rounds = self.max_rounds
                continue
            if not calls and not reading.text and not before:
                if messages[-1]["role"] == "tool":
                    # It thinks that there is nothing more to say, once a tool has done the work.
                    reading.text = _result_text(messages[-1]["content"])
                    yield Step(TEXT, reading.text)
                elif was_silent:
                    raise ToolError("The language model says nothing to that. Ask in other words.")
                else:
                    # Small models are silent once in a hundred times, and not twice.
                    was_silent = True
                    continue
            messages.append(_spoken(reading, calls, len(messages)))
            if not calls:
                yield Step(END, reading.reason)
                return
            if any(call.name in others for call in calls):
                yield Step(END, "tool_calls")
                return
            rounds += 1
            obstacles = []
            for call in calls:
                tool = by_name.get(call.name)
                if tool and not (tool.get("annotations") or {}).get("readOnlyHint"):
                    known = []
                known.append(call)
                yield Step(CALL, call=call)
                obstacles.append((yield from self._use(call, tool, messages, cancel)))
            if any(obstacles):
                # The model cannot do anything about it, and small ones claim that they
                # have done the work. So this is the answer, and the user goes on.
                text = "\n".join(dict.fromkeys(filter(None, obstacles)))
                messages.append({"role": "assistant", "content": text})
                yield Step(TEXT, before + text)
                yield Step(END, "stop")
                return

    def _use(
        self,
        call: Call,
        tool: Tool | None,
        messages: list[Message],
        cancel: CancelToken | None,
    ) -> Generator[Step, None, str]:
        """Carry out a call and add its result to the conversation.

        Returns what the user has to hear if this was not allowed.
        """
        refusal = obstacle = ""
        if tool is None:
            refusal = f"There is no tool {call.name}."
        else:
            answer = self._may(call, tool)
            if isinstance(answer, str):
                refusal = obstacle = answer
            elif not answer:
                refusal, obstacle = NOT_WANTED, _NOT_DONE
        if refusal:
            result = {"content": [{"type": "text", "text": refusal}], "isError": True}
        else:
            result = {}
            with closing(self._call(call, cancel)) as steps:
                for step in steps:
                    if isinstance(step, Step):
                        yield step
                    else:
                        result = step
        content = self._content(result)
        failed = bool(result.get("isError"))
        message: Message = {"role": "tool", "tool_call_id": call.id, "content": content}
        if failed and not obstacle:
            message["hint"] = _FAILED.format(call.name)
        messages.append(message)
        yield Step(RESULT, _result_text(content), call=call, failed=failed)
        return obstacle

    def _may(self, call: Call, tool: Tool) -> bool | str:
        """Whether the user allows a call. A text says why nobody could be asked."""
        if self.confirm is None or (tool.get("annotations") or {}).get("readOnlyHint"):
            return True
        return self.confirm(call, tool)

    def _call(self, call: Call, cancel: CancelToken | None) -> Generator[Step | dict[str, Any]]:
        """Yields what a tool reports, and at the end its result."""
        arrived: queue.SimpleQueue[Any] = queue.SimpleQueue()
        # The tool also ends if nobody waits for it any more.
        ending = CancelToken()
        remove = cancel and cancel.on_cancel(lambda: ending.cancel(cancel.reason))

        def progress(done: float, total: float | None, message: str | None) -> None:
            arrived.put(Step(PROGRESS, message or "", call=call, done=done, total=total))

        def work() -> None:
            try:
                arrived.put(
                    self.client.call_tool(
                        call.name,
                        call.arguments,
                        max_text=self.result_room(),
                        on_progress=progress,
                        cancel=ending,
                        timeout=_TOOL_SECONDS,
                    )
                )
            except BaseException as exc:
                arrived.put(exc)

        # The tool runs on another thread, so that its reports can be passed on.
        threading.Thread(target=work, name="tool of the chat", daemon=True).start()
        try:
            while True:
                item = arrived.get()
                if isinstance(item, (RpcError, CannotAsk)):
                    item = {"content": [{"type": "text", "text": str(item)}], "isError": True}
                if isinstance(item, BaseException):
                    raise item
                yield item
                if not isinstance(item, Step):
                    return
        finally:
            if remove:
                remove()
            ending.cancel("nobody waits for the answer any more")

    def _content(self, result: dict[str, Any]) -> Any:
        """A result as the content of a message."""
        texts, images = [], []
        for block in result.get("content") or ():
            if block["type"] == "text":
                texts.append(block["text"])
            elif block["type"] == "image" and self.facts().get("images"):
                url = f"data:{block['mimeType']};base64,{block['data']}"
                if any(url == seen for message in self._recent for seen in _pictures(message)):
                    texts.append("This is the picture that you see above.")
                else:
                    images.append({"type": "image_url", "image_url": {"url": url}})
            elif block["type"] == "resource_link":
                texts.append(f"{block['name']}: {block['uri']}")
            elif "text" in (block.get("resource") or {}):
                texts.append(block["resource"]["text"])
            else:
                texts.append(f"[Something of the type {block['type']}, which you cannot see]")
        # A server of another kind does not know about the limit.
        text = shorten(clean("\n".join(texts)), self.result_room())
        text = text or ("[a picture]" if images else "[no text]")
        return [{"type": "text", "text": text}, *images] if images else text

    # -- making it fit ----------------------------------------------------

    def _room(self) -> int:
        """How many tokens the model can remember."""
        return int(self.facts().get("context") or _USUAL_CONTEXT)

    def result_room(self) -> int:
        """How many characters the result of a tool may have."""
        return max(_MIN_RESULT, int(self._room() * _RESULT_SHARE * self._bytes_per_token))

    def _chat(
        self,
        tools: Sequence[Tool],
        messages: Sequence[Message],
        may_call: bool,
        cancel: CancelToken | None,
        **options: Any,
    ) -> Generator[dict[str, Any]]:
        """Send what fits into the memory of the model."""
        opening = self.opening()
        beginning = self._beginning(tools)
        if self._kept is not None and beginning:
            self._kept.recall(beginning)

        reads = any(tool["name"] == "read_file" for tool in tools)

        def write(chosen: Iterable[Message], situation: str) -> dict[str, Any]:
            chosen = [_point_out(message) for message in chosen] if reads else chosen
            return self._form.request(
                opening, tools, chosen, situation=situation, rules=_RULES, may_call=may_call
            )

        for attempt in range(4):
            empty = write([], self._situation(tools, messages))
            size = _size(empty.get("messages")) + _size(empty.get("tools"))
            tokens = self._room() * (1 - _ANSWER_SHARE)
            tokens = max(tokens, self._room() - _FREE_TOKENS)
            recent = _recent(messages, int(tokens * self._bytes_per_token) - size)
            self._recent = recent
            request = write(recent, self._situation(tools, recent))
            try:
                request = {**self.options, **request, **options}
                yield from self.model.chat(request, cancel=cancel)
                if self._kept is not None and beginning:
                    self._kept.note(beginning)
                return
            except TooLong as exc:
                if attempt == 3 or not exc.tokens:
                    raise
                # Now it is known how many tokens so many bytes really are.
                sent = _size(request.get("messages")) + _size(request.get("tools"))
                measured = sent / exc.tokens
                self._bytes_per_token = min(measured, self._bytes_per_token) * 0.9
                messages = _shorter(messages) if attempt else messages


def _progress(events: Generator[dict[str, Any]]) -> Generator[Step]:
    with closing(events):
        for event in events:
            progress = event.get("prompt_progress")
            if progress:
                yield _reading(progress)


def _thought_in(event: dict[str, Any]) -> str:
    """What a model thinks in one piece of its answer."""
    deltas = (choice.get("delta") or {} for choice in event.get("choices") or ())
    return "".join(str(delta.get("reasoning_content") or "") for delta in deltas)


def _reading(progress: dict[str, Any]) -> Step:
    return Step(READING, done=progress.get("processed", 0), total=progress.get("total", 0))


def _result_text(content: Any) -> str:
    """What a tool has said, without the pictures."""
    return str(content if isinstance(content, str) else content[0]["text"])


def _spoken(reading: Reading, calls: list[Call], number: int) -> Message:
    message: Message = {"role": "assistant", "content": reading.text}
    if calls:
        for index, call in enumerate(calls):
            call.id = call.id or f"call_{number}_{index}"
        message["tool_calls"] = [call.to_dict() for call in calls]
    return message


def _give_up(messages: Sequence[Message]) -> None:
    """The model may not use a tool any more, so the user does not tell it to try one."""
    for message in reversed(messages):
        if message["role"] != "tool":
            return
        name, failed, _ = message.get("hint", "").partition(" has failed. ")
        if failed:
            message["hint"] = _GIVE_UP.format(name)


def _point_out(message: Message) -> Message:
    """Tell the model that it sees the pictures in a question already."""
    content = message.get("content")
    if message["role"] != "user" or not isinstance(content, list):
        return message
    places = [i for i, piece in enumerate(content, 1) if piece.get("type") == "image_url"]
    if not places:
        return message
    which, them = ("this picture", "it") if len(places) == 1 else ("these pictures", "them")
    note = {"type": "text", "text": _SEEN.format(which, them)}
    return {**message, "content": [*content[: places[-1]], note, *content[places[-1] :]]}


def _pictures(message: Message) -> Iterator[Any]:
    """The addresses of the pictures in a message, which may come from an app."""
    content = message.get("content")
    for piece in content if isinstance(content, list) else ():
        given = piece.get("image_url")
        yield given.get("url") if isinstance(given, dict) else given


def _size(value: Any) -> int:
    """How many bytes a model has to read, more or less."""
    if value is None:
        return 0
    if isinstance(value, str):
        return len(value.encode("utf-8", "replace"))
    if isinstance(value, list):
        return sum(_size(item) for item in value)
    if isinstance(value, dict):
        if value.get("type") in ("image_url", "input_audio"):
            return _IMAGE_BYTES
        return sum(len(key) + _size(item) + 4 for key, item in value.items())
    return len(json.dumps(value))


def _recent(messages: Sequence[Message], room: int) -> list[Message]:
    """The part of a conversation for which there is room.

    Whole questions are left out, the oldest first. This happens rarely, but then
    half of the room gets free. The same conversation always leads to the same
    result, and one more question seldom to another, so that the model has to
    read little.
    """
    turns: list[list[Message]] = []
    for message in messages:
        if message["role"] == "user" or not turns:
            turns.append([])
        turns[-1].append(message)
    first = 0
    size = 0
    sizes = [_size(turn) for turn in turns]
    for index, one in enumerate(sizes):
        size += one
        if size > room:
            while first < index and size > room // 2:
                size -= sizes[first]
                first += 1
    return [message for turn in turns[first:] for message in turn]


def _shorter(messages: Sequence[Message]) -> list[Message]:
    """The last question with half as long results, if there is no other way."""
    last = max(i for i, message in enumerate(messages) if message["role"] == "user")
    found = []
    for message in messages[last:]:
        content = message.get("content")
        if message["role"] == "tool" and isinstance(content, str):
            message = {**message, "content": shorten(content, len(content) // 2)}  # noqa: PLW2901
        found.append(message)
    return found
