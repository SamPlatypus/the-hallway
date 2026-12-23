"""What a tool, resource or prompt can do besides returning a value."""

from __future__ import annotations

import json
import time
from zlib import crc32

from ..errors import CannotAsk, ToolError

TYPE_CHECKING = False
if TYPE_CHECKING:
    from typing import Any


class ContextLink:
    """Connects a :class:`Context` with the request it belongs to.

    There is one implementation for code that runs inside the server and one
    for code that runs in a process of its own.
    """

    #: What the client can do: ``elicitation``, ``sampling``, ``roots``.
    abilities: frozenset[str] = frozenset()
    #: The name of the client, if it told.
    client = ""
    #: A directory for files that belong to this plugin or application.
    data_dir = ""
    #: When the time is up, on the clock of ``time.monotonic``.
    deadline: float | None = None
    #: Whether the user is being asked. The time does not count then.
    asking = False
    #: Set when nobody waits for the result any more.
    ended = False

    def progress(self, done: float, total: float | None, message: str | None) -> None:
        raise NotImplementedError

    def log(self, level: str, data: Any) -> None:
        raise NotImplementedError

    def updated(self, uri: str) -> None:
        raise NotImplementedError

    def ask(self, requests: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
        """Send requests to the client and return its answers."""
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
        return None if deadline is None else max(0.0, deadline - time.monotonic())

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
        """Whether the client's language model can be used."""
        return "sampling" in self._link.abilities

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
        """Let the client's language model answer a prompt."""
        if not self.can_sample:
            raise CannotAsk(
                "This needs a language model, but the app in use does not offer one.", "sampling"
            )
        params: dict[str, Any] = {
            "messages": [{"role": "user", "content": {"type": "text", "text": prompt}}],
            "maxTokens": max_tokens,
        }
        if system is not None:
            params["systemPrompt"] = system
        if temperature is not None:
            params["temperature"] = temperature
        content = self._ask("sampling/createMessage", params).get("content")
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
        # The function may run again from the start. The same question then has
        # the same name, and the answer is known already. The checksum makes sure
        # that a "yes" to "Delete a.txt?" is not taken for one to "Delete b.txt?".
        self._questions += 1
        text = json.dumps([method, params], sort_keys=True)
        key = f"question-{self._questions}-{crc32(text.encode()):08x}"
        request: dict[str, Any] = {"method": method}
        if params is not None:
            request["params"] = params
        return self._link.ask({key: request})[key]
