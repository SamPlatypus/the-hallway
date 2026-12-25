"""Resources for clients that only know tools.

Resources are meant for the app: a person picks one and gives it to the model.
Many apps cannot do that, the server of llama.cpp among them. For these there
are up to two tools, ``read_resource`` and ``list_resources``. They appear only
if there is something to read that no other tool can reach, because every tool
takes up some of the memory of a small model.
"""

from __future__ import annotations

import threading

from ..errors import NotFound, RpcError, ToolError
from ..kit.reply import as_block
from ..kit.text import fit, fold
from ..protocol import versions
from ..registry.definitions import RESOURCE, TEMPLATE
from ..registry.registry import Entry

TYPE_CHECKING = False
if TYPE_CHECKING:
    from typing import Any

    from ..server.context import RequestContext
    from ..server.core import Server
    from .feature import Resources

#: How many characters the list in the description may have.
_MAX_LISTED_CHARS = 900
#: How many results a search shows.
_MAX_FOUND = 40
#: Up to so many addresses, a model has to choose one of them.
_MAX_ENUM = 20
_READ_ONLY = {"readOnlyHint": True, "openWorldHint": False}
#: Another server that passes on the resources does not need these tools as well.
_META = {versions.META_BRIDGE: True}
#: What a note at the end of a list needs.
_NOTE_CHARS = 100
_SOURCE = "resource tools"


class ResourceTools:
    """Offers ``read_resource`` and ``list_resources`` if they are needed."""

    name = "resource tools"

    def __init__(self, resources: Resources, *, max_text: int = 20_000) -> None:
        """``max_text`` is how many characters a tool may return."""
        self._max_text = max_text
        self._resources = resources
        self._registry = resources.registry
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
        if "resources" in lists and self._is_running:
            self._update()

    def _update(self) -> None:
        with self._lock:
            wanted = self._definitions()
            if wanted == self._offered:
                return
            self._offered = wanted
            targets = {"read_resource": _Target(self._read), "list_resources": _Target(self._list)}
            entries = [Entry("tool", d, target=targets[d["name"]]) for d in wanted]
            # A plugin that has a tool with the same name goes first.
            self._registry.publish(_SOURCE, entries, priority=100)

    # -- what models are told --------------------------------------------

    def _definitions(self) -> list[dict[str, Any]]:
        found = [
            entry
            for kind in (RESOURCE, TEMPLATE)
            for entry in self._registry.entries(kind)
            if not entry.extra.get("has_tool")
        ]
        if not found:
            return []
        lines = []
        room = _MAX_LISTED_CHARS
        for entry in found:
            line = _line(entry.key, entry.definition)
            room -= len(line)
            if room < 0:
                break
            lines.append(line)
        is_complete = len(lines) == len(found)
        has_index = any(entry.extra.get("index") for entry in found)
        uri: dict[str, Any] = {"type": "string", "description": "The address"}
        if is_complete and len(found) <= _MAX_ENUM and all(e.kind == RESOURCE for e in found):
            uri["enum"] = [entry.key for entry in found]
        elif any(entry.kind == TEMPLATE for entry in found):
            uri["description"] = "The address, with a value in place of every {name}"
        rest = "" if is_complete else "\nlist_resources shows more."
        definitions = [
            {
                "name": "read_resource",
                "description": "Reads one of these addresses:\n" + "\n".join(lines) + rest,
                "inputSchema": {
                    "type": "object",
                    "properties": {"uri": uri},
                    "required": ["uri"],
                    "additionalProperties": False,
                },
                "annotations": _READ_ONLY,
                "_meta": _META,
            }
        ]
        if has_index or not is_complete:
            search = {"type": "string", "description": "Words to look for. Leave it out for all"}
            definitions.append(
                {
                    "name": "list_resources",
                    "description": "Lists the addresses that read_resource can read.",
                    "inputSchema": {
                        "type": "object",
                        "properties": {"search": search},
                        "additionalProperties": False,
                    },
                    "annotations": _READ_ONLY,
                    "_meta": _META,
                }
            )
        return definitions

    # -- doing it --------------------------------------------------------

    def _read(self, arguments: dict[str, Any], request: RequestContext) -> dict[str, Any]:
        uri = arguments["uri"].strip()
        try:
            found = self._resources.read(uri, request)["contents"]
        except NotFound as exc:
            raise NotFound(f"{exc}{self._hint(uri, request, str(exc))}") from None
        except RpcError as exc:
            raise ToolError(exc.message) from None
        return {"content": [_block(item) for item in found]}

    def _hint(self, uri: str, request: RequestContext, text: str) -> str:
        """What else a model may have meant."""
        from difflib import get_close_matches

        if "Did you mean" in text:
            return ""
        if "{" in uri:
            return ". Put a value in place of every {name}"
        names = [definition["uri"] for definition in self._resources.without_tool(request)]
        close = get_close_matches(uri, names, n=3)
        return f". Did you mean {' or '.join(close)}?" if close else ""

    def _list(self, arguments: dict[str, Any], request: RequestContext) -> dict[str, Any]:
        words = fold(arguments.get("search") or "").split()
        lines = []
        for definition in self._resources.without_tool(request):
            line = _line(definition["uri"], definition)
            if all(word in fold(line) for word in words):
                lines.append(line)
        for entry in self._registry.entries(TEMPLATE):
            if entry.extra.get("index") or entry.extra.get("has_tool"):
                continue
            line = _line(entry.key, entry.definition)
            if all(word in fold(line) for word in words):
                lines.append(line)
        room = min(self._max_text, request.max_text) - _NOTE_CHARS
        text = fit(lines, _MAX_FOUND, room, "more. Search for words to find fewer.")
        text = text or "Nothing found. Leave out the search to see everything."
        return {"content": [{"type": "text", "text": text}]}


class _Target:
    """Lets the tools use the request, which ordinary tools never see."""

    def __init__(self, function: Any) -> None:
        self._function = function

    def serve(
        self, params: dict[str, Any], request: RequestContext, action: str = "handle"
    ) -> dict[str, Any]:
        result: dict[str, Any] = self._function(params, request)
        return result


def _line(uri: str, definition: dict[str, Any]) -> str:
    text = (definition.get("description") or definition.get("title") or "").split("\n")[0]
    name = definition.get("name", "")
    # The name often only repeats the address.
    text = text or ("" if name in uri else name)
    return f"{uri} - {text}" if text else uri


def _block(item: dict[str, Any]) -> dict[str, Any]:
    """What a tool returns for something that was read."""
    return {"type": "text", "text": item["text"]} if "text" in item else as_block(item)
