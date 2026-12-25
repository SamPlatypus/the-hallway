"""What a tool, resource or prompt can do besides returning a value."""

from __future__ import annotations

import json
import time
from zlib import crc32

from ..errors import CannotAsk, ToolError

TYPE_CHECKING = False
if TYPE_CHECKING:
    from typing import Any

    from .reply import Reply


class ContextLink:
    """Connects a :class:`Context` with the request it belongs to.

    There is one implementation for code that runs inside the server and one
    for code that runs in a process of its own.
    """

    #: What the client can do: ``elicitation``, ``sampling``, ``roots``. With
    #: ``model``, the server has a language model of its own.
    abilities: frozenset[str] = frozenset()
    #: The name of the client, if it told.
    client = ""
    #: A directory for files that belong to this plugin or application.
    data_dir = ""
    #: When the time is up, compared with :meth:`now`.
    deadline: float | None = None
    #: How many characters the result of a tool may have.
    max_text = 20_000
    #: Whether a prompt or another tool wants the result, and not a client.
    is_inner = False
    #: Set when nobody waits for the result any more.
    ended = False

    def now(self) -> float:
        """The time. It may stand still while somebody else has to think."""
        return time.monotonic()

    def finish(self, value: Any) -> Any:
        """What a function returned. If it was ``async``, wait for it."""
        from .item import finish

        return finish(value)

    def end(self) -> None:
        """Nobody waits for the result any more."""
        self.ended = True

    def progress(self, done: float, total: float | None, message: str | None) -> None:
        raise NotImplementedError

    def log(self, level: str, data: Any) -> None:
        raise NotImplementedError

    def updated(self, uri: str) -> None:
        raise NotImplementedError

    def ask(self, requests: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
        """Send requests to the client and return its answers."""
        raise NotImplementedError

    def use(self, kind: str, key: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """Use something that the server offers. See :mod:`hallway.server.inner`."""
        raise NotImplementedError


class Context:
    """Passed to every function that has a parameter named ``ctx``.

    If somebody cancels the call or its time is up, the functions of this
    object do not return. The function then ends as if it had been interrupted
    with Ctrl+C, so ``finally`` blocks still run.
    """

    def __init__(self, link: ContextLink) -> None:
        self._link = link
        self._questions = 0

    # -- facts -----------------------------------------------------------

    @property
    def data_dir(self) -> str:
        """A directory where files may be kept. It is not shared with others."""
        return self._link.data_dir

    @property
    def time_left(self) -> float | None:
        """Seconds until the call is ended, or None if there is no limit."""
        deadline = self._link.deadline
        return None if deadline is None else max(0.0, deadline - self._link.now())

    @property
    def max_text(self) -> int:
        """How many characters the result of a tool may have. The rest is cut off.

        A tool that knows what matters can choose better than that.
        """
        return self._link.max_text

    @property
    def client(self) -> str:
        """The name of the program that made the call, or an empty text."""
        return self._link.client

    @property
    def can_ask(self) -> bool:
        """Whether the user can be asked something."""
        return "elicitation" in self._link.abilities

    @property
    def can_sample(self) -> bool:
        """Whether there is a language model for :meth:`sample`."""
        return not self._link.abilities.isdisjoint(("model", "sampling"))

    @property
    def wants_data(self) -> bool:
        """Whether a prompt or another tool will use the result, and not a model.

        They can do more with a :class:`~hallway.Reply` than with a text, and
        need not save words.
        """
        return self._link.is_inner

    # -- while working ---------------------------------------------------

    def progress(self, done: float, total: float | None = None, message: str | None = None) -> None:
        """Tell the user how far the work is. May be called as often as you like."""
        self._link.progress(done, total, message)

    def log(self, message: Any, level: str = "info") -> None:
        """Send a note to the client. Anything that JSON knows will do."""
        self._link.log(level, message)

    def updated(self, uri: str) -> None:
        """Tell everybody who follows a resource that its content has changed."""
        self._link.updated(uri)

    # -- using what the server offers ------------------------------------

    def read(self, uri: str) -> Reply:
        """Read a resource of this server, such as ``device://battery``.

        For a file in a shared folder, ``notes/todo.md`` is enough. The result is
        a text with the data behind it: ``ctx.read(uri).data``. A plugin has to
        declare what it reads: ``NEEDS = {"resources": [uri]}``.
        """
        from .reply import from_resource

        return from_resource(self._link.use("resource", uri, {}))

    def call(self, tool: str, /, **arguments: Any) -> Reply:
        """Call another tool of this server.

        Only tools that change something can call others that do. A plugin has to
        declare what it calls: ``NEEDS = {"tools": [name]}``.
        """
        from .content import plain
        from .reply import from_tool, text_of

        result = self._link.use("tool", tool, plain(arguments))
        if result.get("isError"):
            raise ToolError(text_of(result["content"]) or f"{tool} failed")
        return from_tool(result)

    def fill(self, prompt: str, /, **arguments: Any) -> Reply:
        """Fill in a prompt of this server. ``messages`` says who speaks in it.

        A plugin has to declare which: ``NEEDS = {"prompts": [name]}``.
        """
        from .content import plain
        from .reply import from_prompt

        return from_prompt(self._link.use("prompt", prompt, plain(arguments)))

    def emit(self, event: str, /, **data: Any) -> None:
        """Tell everybody that something has happened: ``ctx.emit("lamp.on", room="kitchen")``.

        Functions marked with ``@on("lamp.on")`` are called soon afterwards, also
        in other plugins, and other programs can hear about it. Whatever says that
        it only reads cannot send events. The plugin ``lamp.py`` may send everything
        that begins with ``lamp.``; anything else it has to declare:
        ``NEEDS = {"events": [name]}``.
        """
        from .content import plain

        self._link.use("event", event, plain(data))

    # -- asking ----------------------------------------------------------

    def ask(self, message: str, /, **fields: Any) -> dict[str, Any] | None:
        """Ask the user to fill in a form. None if they decline.

        Every field is a type, or a type with details::

            answer = ctx.ask("Which one?", city=str, days=Annotated[int, Field(minimum=1)])

        Newer clients repeat the whole call with the answer, so **your function
        may run again from the start**. Ask before you change anything. The
        answer counts only for this very question: if the function asks something
        else the next time, the user is asked again.
        """
        if not self.can_ask:
            raise CannotAsk(
                "This needs an answer from the user, but the app in use cannot ask them.",
                "elicitation",
            )
        from .hints import shape_of

        shapes = {name: shape_of(hint) for name, hint in fields.items()}
        schema = {
            "type": "object",
            "properties": {name: shape for name, (shape, _) in shapes.items()},
            "required": [name for name, (shape, _) in shapes.items() if "default" not in shape],
        }
        answer = self._ask(
            "elicitation/create", {"mode": "form", "message": message, "requestedSchema": schema}
        )
        if answer.get("action") != "accept":
            return None
        content = answer.get("content") or {}
        from ..registry.schema import Schema

        problems = Schema(schema).problems(content)
        if problems:
            raise ToolError(f"The answer of the user cannot be used: {problems[0]}")
        converted = {}
        for name, value in content.items():
            convert = shapes[name][1] if name in shapes else None
            converted[name] = value if convert is None else convert(value)
        return converted

    def confirm(self, message: str) -> bool:
        """Ask the user for permission."""
        return self.ask(message) is not None

    def sample(
        self,
        prompt: str,
        *,
        system: str | None = None,
        max_tokens: int = 500,
        temperature: float | None = None,
    ) -> str:
        """Let a language model answer a prompt.

        That is the server's own, if it has one, or else the one of the client.
        """
        params: dict[str, Any] = {
            "messages": [{"role": "user", "content": {"type": "text", "text": prompt}}],
            "maxTokens": max_tokens,
        }
        if system is not None:
            params["systemPrompt"] = system
        if temperature is not None:
            params["temperature"] = temperature
        return self.generate(params)

    def generate(self, params: dict[str, Any], *, name: str = "") -> str:
        """Like :meth:`sample`, with ``params`` in the form of the protocol.

        They are those of ``sampling/createMessage``. With a ``name``, an answer
        counts for every question of that name, even if its text has changed
        since the client was asked.
        """
        method = "sampling/createMessage"
        key = self._key([method, params], name)
        client_can = "sampling" in self._link.abilities
        answer = None
        if "model" in self._link.abilities:
            try:
                answer = self._link.use("model", key, params)
            except CannotAsk:  # it is not running
                if not client_can:
                    raise
        elif not client_can:
            raise CannotAsk(
                "This needs a language model, but the app in use does not offer one.", "sampling"
            )
        if answer is None:
            answer = self._link.ask({key: {"method": method, "params": params}})[key]
        content = answer.get("content")
        parts = content if isinstance(content, list) else [content]
        return "".join(
            part.get("text", "") for part in parts if isinstance(part, dict) and "text" in part
        )

    def roots(self) -> list[dict[str, Any]]:
        """The directories that the client works in, as ``{"uri", "name"}``."""
        if "roots" not in self._link.abilities:
            return []
        found = self._ask("roots/list", None).get("roots")
        return found if isinstance(found, list) else []

    def ask_client(self, requests: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
        """Send requests in the form of the protocol, all at the same time.

        For what the functions above do not offer, such as several questions at
        once or a page that the user has to open. Every request has a name, and
        the answer has the same::

            page = {"mode": "url", "message": "Log in", "url": "http://localhost:8080/login"}
            answers = ctx.ask_client({"login": {"method": "elicitation/create", "params": page}})
            if answers["login"]["action"] == "accept": ...
        """
        return self._link.ask(requests)

    def _ask(self, method: str, params: dict[str, Any] | None) -> dict[str, Any]:
        key = self._key([method, params])
        request: dict[str, Any] = {"method": method}
        if params is not None:
            request["params"] = params
        return self._link.ask({key: request})[key]

    def _key(self, question: Any, name: str = "") -> str:
        # The function may run again from the start. The same question then has
        # the same key, and the answer is known already. The checksum makes sure
        # that a "yes" to "Delete a.txt?" is not taken for one to "Delete b.txt?".
        self._questions += 1
        text = name or json.dumps(question, sort_keys=True)
        return f"question-{self._questions}-{crc32(text.encode()):08x}"
