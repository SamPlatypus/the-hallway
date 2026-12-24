"""``prompts/list`` and ``prompts/get``."""

from __future__ import annotations

import time

from .. import log
from ..errors import CannotAsk, RpcError, ToolError
from ..kit import content
from ..kit.inline import Shelf
from ..protocol import jsonrpc
from ..registry import listing
from ..registry.definitions import PROMPT
from ..server import inner

TYPE_CHECKING = False
if TYPE_CHECKING:
    from typing import Any

    from ..registry.registry import Entry, Registry
    from ..server.context import RequestContext
    from ..server.core import Server

_log = log.get("prompts")


class Prompts:
    """The part of a server that offers prompts.

    ``timeout`` applies to the application's own prompts that do not set one.
    ``max_text`` is how many characters a prompt may have when it is filled in,
    because a model cannot use a text that does not fit into its memory.
    """

    name = "prompts"

    def __init__(
        self,
        registry: Registry,
        *,
        timeout: float | None = 30.0,
        max_text: int = 20_000,
        data_dir: str = "",
    ) -> None:
        self.registry = registry
        self.max_text = max_text
        self._shelf = Shelf(registry, "prompts", seconds=timeout)
        self._shelf.data_dir = data_dir
        self._server: Server | None = None

    def add(self, *things: Any) -> None:
        """Offer functions marked with ``@prompt``, :class:`Prompt` objects or classes.

        May also be called while the server is running.
        """
        self._shelf.add(*things)

    def remove(self, *names: str) -> bool:
        """Withdraw prompts that were added with :meth:`add`. False if there were none."""
        return self._shelf.remove((PROMPT, name) for name in names) > 0

    # -- as a part of a server --------------------------------------------

    def install(self, server: Server) -> None:
        self._server = server
        listing.install(server, self.registry, PROMPT)
        server.method("prompts/get", self._get, lane="heavy")
        server.offers[inner.PROMPT] = lambda request, name, given: self.fill(name, given, request)

    def capabilities(self, era: str) -> dict[str, Any]:
        return {"prompts": {"listChanged": True}}

    def start(self) -> None:
        self._shelf.publish()

    def stop(self) -> None:
        pass

    # -- filling in ------------------------------------------------------

    def fill(
        self,
        name: str,
        arguments: dict[str, Any],
        request: RequestContext,
        *,
        max_text: int | None = None,
    ) -> dict[str, Any]:
        """Fill in a prompt on behalf of a client. Returns a ``GetPromptResult``.

        Raises :class:`RpcError` if the name or the arguments are wrong, and
        :class:`ToolError` if something else is.
        """
        self.registry.refresh()
        entry = self.registry.get(PROMPT, name)
        if entry is None:
            raise _invalid(self._unknown(name))
        params = {
            "arguments": check_arguments(entry, arguments),
            "max_text": max_text or self.max_text,
        }
        started = time.monotonic()
        failed = True
        try:
            result: dict[str, Any] = entry.target.serve(params, request)
            failed = False
        finally:
            milliseconds = round((time.monotonic() - started) * 1000, 1)
            _log.debug("%s %s in %.1f ms", name, "failed" if failed else "filled in", milliseconds)
            if self._server is not None:
                data = {"name": name, "failed": failed, "ms": milliseconds}
                self._server.emit("prompt", data)
        return result

    def _get(self, request: RequestContext, params: dict[str, Any]) -> dict[str, Any]:
        name = params.get("name")
        arguments = params.get("arguments")
        if not isinstance(name, str):
            raise _invalid('"name" must be a string')
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            raise _invalid('"arguments" must be an object')
        try:
            result = self.fill(name, arguments, request)
        except CannotAsk:
            raise  # the protocol has an error of its own for this
        except ToolError as exc:
            raise RpcError(jsonrpc.INTERNAL_ERROR, str(exc), {"name": name}) from None
        return self._finish(result, name, request.protocol_version)

    def _finish(self, result: dict[str, Any], name: str, version: str) -> dict[str, Any]:
        """Prepare the messages for a client that speaks a certain version."""
        messages = result["messages"]
        blocks = [message["content"] for message in messages]
        finished = {
            **result,
            "messages": [
                {"role": message["role"], "content": block}
                for message, block in zip(  # noqa: B905 - one block per message
                    messages, content.adapt(blocks, version, self.max_text, "")
                )
            ],
        }
        entry = self.registry.get(PROMPT, name)
        description = None if entry is None else entry.definition.get("description")
        if description:
            finished.setdefault("description", description)
        return finished

    def _unknown(self, name: str) -> str:
        from .filters import similar

        names = [entry.key for entry in self.registry.entries(PROMPT)]
        return f"Unknown prompt: {name}{similar(name, names)}"


def check_arguments(entry: Entry, given: dict[str, Any]) -> dict[str, Any]:
    """Return the arguments of a prompt in the types that its author wants.

    On the wire, all of them are texts. Forms send an empty one for a field that
    nobody has filled in. Raises :class:`RpcError` with everything that is wrong.
    """
    from .filters import similar, text

    arguments = {argument["name"]: argument for argument in entry.definition.get("arguments", ())}
    problems = []
    values = {}
    for name, value in given.items():
        if name not in arguments:
            hint = similar(name, arguments) if arguments else ""
            problems.append(f"there is no argument {name}{hint}")
        elif value is not None and text(value).strip():
            values[name] = value if isinstance(value, str) else text(value)
    for name, argument in arguments.items():
        if argument.get("required") and name not in values:
            about = argument.get("description")
            problems.append(f"{name} is missing{f' ({about})' if about else ''}")
    if not problems and "arguments" in entry.extra:
        schema = entry.schema("arguments")
        if schema.problems(values):
            from ..tools.repair import repair

            values = repair(values, entry.extra["arguments"])
            problems = [str(problem) for problem in schema.problems(values)]
    if problems:
        raise _invalid(f"{entry.key}: {'; '.join(problems)}")
    return values


def _invalid(text: str) -> RpcError:
    return RpcError(jsonrpc.INVALID_PARAMS, f"Invalid params: {text}")
