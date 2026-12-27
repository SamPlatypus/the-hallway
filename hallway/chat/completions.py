"""A language model with tools for any chat app.

Many apps can use a server that speaks the protocol of OpenAI. They only need
its address, such as ``http://127.0.0.1:8765/v1``, and a password. The model
stays the one in llama-server. In between, this module lets it use the tools:
the app only sees the answer, and what was done as the thoughts of the model.
"""

from __future__ import annotations

import json
import os
import threading
import time
from contextlib import closing

from .. import log
from ..errors import CannotAsk, HallwayError, RequestCancelled
from ..protocol import jsonrpc
from ..server.cancel import CancelToken
from ..transport.http1 import HttpError
from ..transport.rest import body_of, reply
from .agent import CALL, END, READING, RESULT, TEXT, THOUGHT, Agent, Step
from .approval import Approval
from .kept import Kept

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Generator, Iterator
    from typing import Any

    from ..app import Hallway
    from ..device.model import LocalModel
    from ..transport.http import Exchange, HttpTransport

_log = log.get("chat")

START = "/v1"
#: How many apps may wait for an answer. The model works for one after the other.
MAX_CHATS = 4
#: Of how many apps it is known how their conversations begin.
_MAX_OPENINGS = 16
#: An app sends the whole conversation every time, with all the photos in it.
_MAX_BYTES = 32 * 1024 * 1024
#: What an app may decide about the model.
_OPTIONS = (
    "chat_template_kwargs",
    "frequency_penalty",
    "logit_bias",
    "max_tokens",
    "min_p",
    "presence_penalty",
    "reasoning_effort",
    "repeat_penalty",
    "seed",
    "stop",
    "temperature",
    "top_k",
    "top_p",
)
_ROLES = ("system", "developer", "user", "assistant", "tool")


class ChatApi:
    """Offers ``/v1/chat/completions`` and ``/v1/models``."""

    def __init__(self, app: Hallway) -> None:
        self._app = app
        self._lock = threading.Lock()
        self._running = 0
        #: How the last conversations began, since an app sends all of it every time.
        self._situations: dict[tuple[str, ...], str] = {}
        #: What the model has read about the tools, for every app.
        self._kept: Kept | None = None
        #: What apps have told the model first. The newest is at the end.
        self._openings: dict[str, None] = {}

    def install(self, transport: HttpTransport) -> None:
        transport.routes[START] = self.serve
        transport.rooms[START] = _MAX_BYTES

    def serve(self, exchange: Exchange) -> None:
        """Answer a request. A :data:`~hallway.transport.http.Route`."""
        request = exchange.request
        path = request.path.rstrip("/")
        if path == f"{START}/chat/completions":
            if request.method != "POST":
                raise HttpError(405, "use POST")
            body = body_of(exchange)
            self._start(exchange, lambda cancel: self._chat(exchange, _Question(body), cancel))
        elif path == f"{START}/models" or path.startswith(f"{START}/models/"):
            if request.method not in ("GET", "HEAD"):
                raise HttpError(405, "use GET")
            self._start(exchange, lambda _: self._models(exchange))
        else:
            raise HttpError(404, f"there is only {START}/chat/completions and {START}/models")

    def _start(self, exchange: Exchange, work: Any) -> None:
        """Let a thread answer, because a model needs its time."""
        with self._lock:
            if self._running >= MAX_CHATS:
                raise HttpError(429, "too many others wait for the language model already")
            self._running += 1
        cancel = CancelToken()
        exchange.on_close = lambda: cancel.cancel("the app has hung up")

        def run() -> None:
            try:
                work(cancel)
            except RequestCancelled:
                exchange.finish()
            except HttpError as exc:
                _refuse(exchange, exc.status, exc.detail)
            except CannotAsk as exc:
                _refuse(exchange, 503, str(exc))  # there is no model
            except HallwayError as exc:
                _refuse(exchange, 500, str(exc))
            except Exception:
                _log.exception("a chat failed")
                _refuse(exchange, 500, "internal error")
            finally:
                with self._lock:
                    self._running -= 1

        threading.Thread(target=run, name="chat", daemon=True).start()

    # -- the models -------------------------------------------------------

    def _models(self, exchange: Exchange) -> None:
        name = self._app.language_model().about().get("name") or "local"
        model = {"id": name, "object": "model", "created": 0, "owned_by": "local"}
        if exchange.request.path.rstrip("/") == f"{START}/models":
            reply(exchange, {"object": "list", "data": [model]})
        else:
            reply(exchange, model)

    # -- answering --------------------------------------------------------

    def _chat(self, exchange: Exchange, question: _Question, cancel: CancelToken) -> None:
        from ..client import Client
        from ..client.links import MemoryLink

        model = self._app.language_model()
        link = MemoryLink(self._app.server, principal=exchange.transport.principal)
        with Client(link, name="chat") as client:
            agent = Agent(
                model,
                client,
                system=question.system or self._app.chat.system,
                only=[] if question.is_plain else None,
                confirm=Approval(self._app.chat, cancel=cancel),
                options=question.options,
                others=question.tools,
                kept=self._kept_for(question, model),
                situations=self._situations,
            )

            def steps() -> Generator[Step]:
                yield from agent.recall(cancel=cancel)
                yield from agent.run(question.messages, cancel=cancel)

            answer = _Answer(str(agent.facts().get("name") or "local"))
            reply_to = self._stream if question.streams else self._collect
            with closing(steps()) as found:
                reply_to(exchange, answer, found, agent, question)

    def _kept_for(self, question: _Question, model: LocalModel) -> Kept | None:
        """What the model has read about the tools, if that is worth a file."""
        if self._app.home is None or question.is_plain:
            return None
        if question.system or question.tools:
            # Some apps tell the model what time it is. Such an opening never comes
            # again, and a file for each would only wear out the storage.
            opening = json.dumps([question.system, question.tools])
            with self._lock:
                is_new = opening not in self._openings
                self._openings.pop(opening, None)
                self._openings[opening] = None
                if len(self._openings) > _MAX_OPENINGS:
                    del self._openings[next(iter(self._openings))]
            if is_new:
                return None
        kept = self._kept
        if kept is None or kept.model.base != model.base:
            kept = self._kept = Kept(model, self._app.home.llama)
        kept.model = model  # it may have another key now
        return kept

    def _stream(
        self,
        exchange: Exchange,
        answer: _Answer,
        steps: Iterator[Step],
        agent: Agent,
        question: _Question,
    ) -> None:
        def send(event: dict[str, Any]) -> None:
            exchange.write(b"data: " + jsonrpc.encode(event) + b"\n\n")

        try:
            is_first = True
            for step in steps:
                if is_first:  # so that an error before this has a status of its own
                    send(answer.piece({"role": "assistant", "content": ""}))
                    is_first = False
                if step.kind == TEXT:
                    send(answer.piece({"content": step.text}))
                elif step.kind == READING and question.wants_progress:
                    progress = {"total": step.total, "processed": step.done}
                    send({**answer.piece({}), "prompt_progress": progress})
                elif step.kind == END:
                    calls = _calls(question)
                    if step.text == "tool_calls":
                        send(answer.piece({"tool_calls": calls}))
                    send(answer.piece({}, step.text))
                else:
                    thought = _thought(step)
                    if thought:
                        send(answer.piece({"reasoning_content": thought}))
            if question.wants_usage:
                send({**answer.piece({}), "choices": [], "usage": _usage(agent)})
        except (HallwayError, OSError) as exc:
            if is_first:
                raise
            # The status was sent long ago, so the error is a part of the stream.
            exchange.write(b"data: " + jsonrpc.encode(_error(500, str(exc))) + b"\n\n")
        exchange.write(b"data: [DONE]\n\n")
        exchange.finish()

    def _collect(
        self,
        exchange: Exchange,
        answer: _Answer,
        steps: Iterator[Step],
        agent: Agent,
        question: _Question,
    ) -> None:
        text = thoughts = ""
        reason = "stop"
        for step in steps:
            if step.kind == TEXT:
                text += step.text
            elif step.kind == END:
                reason = step.text
            else:
                thoughts += _thought(step)
        message: dict[str, Any] = {"role": "assistant", "content": text}
        if thoughts:
            message["reasoning_content"] = thoughts
        if reason == "tool_calls":
            message["tool_calls"] = _calls(question)
        reply(exchange, answer.whole(message, reason, _usage(agent)))


class _Question:
    """What an app wants to know, checked."""

    def __init__(self, body: Any) -> None:
        if not isinstance(body, dict):
            raise HttpError(400, "the body must be an object")
        messages = body.get("messages")
        if not isinstance(messages, list) or not messages:
            raise HttpError(400, '"messages" must be a list with at least one message')
        self.system = ""
        self.messages: list[dict[str, Any]] = []
        for message in messages:
            if not isinstance(message, dict) or message.get("role") not in _ROLES:
                raise HttpError(400, f"every message needs a role: {', '.join(_ROLES)}")
            content = _content(message.get("content"))
            if message["role"] in ("system", "developer"):
                self.system = "\n".join(filter(None, [self.system, _text(content)]))
            else:
                self.messages.append({**message, "content": content})
        if not self.messages:
            raise HttpError(400, "there is no question")
        self.streams = bool(body.get("stream"))
        self.wants_progress = bool(body.get("return_progress"))
        self.wants_usage = bool((body.get("stream_options") or {}).get("include_usage"))
        self.options = {name: body[name] for name in _OPTIONS if body.get(name) is not None}
        if body.get("max_completion_tokens") is not None:
            self.options["max_tokens"] = body["max_completion_tokens"]
        #: Whether the app wants to have the bare model.
        self.is_plain = body.get("tool_choice") == "none"
        form = body.get("response_format")
        if isinstance(form, dict) and form.get("type") not in (None, "text"):
            # An answer of an exact form cannot contain calls.
            self.options["response_format"] = form
            self.is_plain = True
        self.tools = [] if self.is_plain else [_tool(tool) for tool in body.get("tools") or ()]


def _content(content: Any) -> Any:
    """The content of a message, which is a text or a list of pieces."""
    if content is None or isinstance(content, str):
        return content or ""
    if isinstance(content, list):
        pieces = [{"type": "text", "text": p} if isinstance(p, str) else p for p in content]
        if all(isinstance(piece, dict) and isinstance(piece.get("type"), str) for piece in pieces):
            if all(piece["type"] == "text" for piece in pieces):
                return "\n".join(str(piece.get("text", "")) for piece in pieces)
            return pieces
    raise HttpError(400, "the content of a message must be a text or a list of pieces")


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    return "\n".join(str(piece.get("text", "")) for piece in content if piece["type"] == "text")


def _tool(tool: Any) -> dict[str, Any]:
    """A tool of the app, in the form of MCP."""
    function = tool.get("function") if isinstance(tool, dict) else None
    if not isinstance(function, dict) or not isinstance(function.get("name"), str):
        raise HttpError(400, "every tool needs a function with a name")
    schema = function.get("parameters")
    return {
        "name": function["name"],
        "description": str(function.get("description") or ""),
        "inputSchema": schema if isinstance(schema, dict) else {"type": "object"},
    }


def _calls(question: _Question) -> list[dict[str, Any]]:
    """What the app has to do, from the last message that the model has written."""
    names = {tool["name"] for tool in question.tools}
    calls = question.messages[-1].get("tool_calls") or ()
    found = [call for call in calls if call["function"]["name"] in names]
    return [{"index": index, **call} for index, call in enumerate(found)]


class _Answer:
    """Writes the pieces of one answer."""

    def __init__(self, model: str) -> None:
        self._about = {
            "id": f"chatcmpl-{os.urandom(12).hex()}",
            "created": int(time.time()),
            "model": model,
        }

    def piece(self, delta: dict[str, Any], reason: str | None = None) -> dict[str, Any]:
        choice = {"index": 0, "delta": delta, "finish_reason": reason}
        return {**self._about, "object": "chat.completion.chunk", "choices": [choice]}

    def whole(self, message: dict[str, Any], reason: str, usage: dict[str, int]) -> dict[str, Any]:
        choice = {"index": 0, "message": message, "finish_reason": reason}
        return {**self._about, "object": "chat.completion", "choices": [choice], "usage": usage}


def _thought(step: Step) -> str:
    """What the user may see of the way to the answer."""
    if step.kind == THOUGHT:
        return step.text
    if step.kind == CALL:
        return f"{step.call}\n"
    if step.kind == RESULT and step.failed:
        return f"That did not work: {step.text}\n"
    return ""


def _usage(agent: Agent) -> dict[str, int]:
    read, written = agent.usage
    return {"prompt_tokens": read, "completion_tokens": written, "total_tokens": read + written}


def _error(status: int, text: str) -> dict[str, Any]:
    kind = "invalid_request_error" if status < 500 else "server_error"
    return {"error": {"message": text, "type": kind, "code": status}}


def _refuse(exchange: Exchange, status: int, text: str) -> None:
    reply(exchange, _error(status, text), status)
