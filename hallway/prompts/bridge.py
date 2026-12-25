"""Prompts for clients that only know tools.

A prompt is chosen by a person, from a menu of the app. Many apps have no such
menu, the server of llama.cpp among them. A prompt with ``tool: true`` is
therefore a tool as well: the language model calls it when it fits, and gets the
text as instructions that it follows. That way, a prompt teaches a model how to
do something, and costs only one line of its memory until it is needed.
"""

from __future__ import annotations

import threading

from ..errors import RpcError, ToolError
from ..kit.reply import text_of
from ..registry.definitions import PROMPT
from ..registry.registry import Entry

TYPE_CHECKING = False
if TYPE_CHECKING:
    from typing import Any

    from ..server.context import RequestContext
    from ..server.core import Server
    from .feature import Prompts

_READ_ONLY = {"readOnlyHint": True, "openWorldHint": False}
#: What the names of the roles in front of the messages need.
_ROLE_CHARS = 100
_SOURCE = "prompt tools"
_LEAD = "Follow these instructions now:\n\n"


class PromptTools:
    """Offers prompts as tools if their authors want that."""

    name = "prompt tools"

    def __init__(self, prompts: Prompts, *, max_text: int = 20_000) -> None:
        """``max_text`` is how many characters a tool may return."""
        self._max_text = max_text
        self._prompts = prompts
        self._registry = prompts.registry
        self._lock = threading.Lock()
        self._offered: list[dict[str, Any]] = []
        self._is_running = False

    # -- as a part of a server --------------------------------------------

    def install(self, server: Server) -> None:
        self._registry.on_change(self._changed)

    def capabilities(self, era: str) -> dict[str, Any]:
        return {}

    def start(self) -> None:
        self._is_running = True
        self._update()

    def stop(self) -> None:
        self._is_running = False

    def _changed(self, lists: set[str]) -> None:
        if "prompts" in lists and self._is_running:
            self._update()

    def _update(self) -> None:
        with self._lock:
            found = [entry for entry in self._registry.entries(PROMPT) if entry.extra.get("tool")]
            wanted = [_definition(entry) for entry in found]
            if wanted == self._offered:
                return
            self._offered = wanted
            entries = [Entry("tool", d, target=_Target(self, d["name"])) for d in wanted]
            # A real tool with the same name goes first.
            self._registry.publish(_SOURCE, entries, priority=100)

    def fill(self, name: str, arguments: dict[str, Any], request: RequestContext) -> dict[str, Any]:
        """Fill in a prompt. Returns the result of a tool."""
        try:
            room = min(self._max_text, request.max_text) - len(_LEAD) - _ROLE_CHARS
            found = self._prompts.fill(name, arguments, request, max_text=room)
        except RpcError as exc:
            raise ToolError(exc.message) from None
        messages = found["messages"]
        has_roles = any(message["role"] != "user" for message in messages)
        blocks: list[dict[str, Any]] = []
        texts: list[str] = []
        for message in messages:
            content = message["content"]
            if content["type"] in ("image", "audio"):
                blocks.append(content)
                continue
            text = text_of([content])
            texts.append(f"{message['role'].capitalize()}: {text}" if has_roles else text)
        text = _LEAD + "\n\n".join(texts)
        return {"content": [{"type": "text", "text": text}, *blocks]}


class _Target:
    """Lets the tool use the request, which ordinary tools never see."""

    __slots__ = ("_name", "_tools")

    def __init__(self, tools: PromptTools, name: str) -> None:
        self._tools = tools
        self._name = name

    def serve(
        self, params: dict[str, Any], request: RequestContext, action: str = "handle"
    ) -> dict[str, Any]:
        return self._tools.fill(self._name, params, request)


def _definition(entry: Entry) -> dict[str, Any]:
    """The tool for a prompt."""
    prompt = entry.definition
    schema = entry.extra.get("arguments") or {"type": "object", "properties": {}}
    properties = {}
    for name, details in schema.get("properties", {}).items():
        choices = entry.extra.get("choices", {}).get(name)
        # A model should see what a person could choose from.
        is_open = choices and "enum" not in details and details.get("type") == "string"
        properties[name] = {**details, "enum": choices} if is_open else details
    definition = {
        "name": prompt["name"],
        "title": prompt.get("title"),
        "description": prompt.get("description") or f"Instructions: {prompt['name']}",
        "inputSchema": {**schema, "properties": properties},
        "annotations": _READ_ONLY,
    }
    return {key: value for key, value in definition.items() if value is not None}
