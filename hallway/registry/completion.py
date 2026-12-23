"""``completion/complete``: suggesting values while a person types.

It works for the arguments of prompts and for the variables in resource
templates. What the server knows already is suggested without asking a plugin.
"""

from __future__ import annotations

import re

from ..errors import RpcError, ToolError
from ..kit.text import fold
from ..protocol import jsonrpc
from ..throttle import ClientThrottle
from .definitions import PROMPT, RESOURCE, TEMPLATE

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Iterable
    from typing import Any

    from ..server.context import RequestContext
    from ..server.core import Server
    from .registry import Entry, Registry

#: The protocol allows no more in one answer.
MAX_VALUES = 100
_MAX_CHARS = 1000
#: One request per letter is normal, and people type fast.
_PER_MINUTE = 600
_WORD_ENDS = re.compile(r"[\W_]+")


class Completion:
    """The part of a server that suggests values for arguments."""

    name = "completion"

    def __init__(self, registry: Registry, *, per_minute: int = _PER_MINUTE) -> None:
        self.registry = registry
        self._throttle = ClientThrottle(per_minute)

    def install(self, server: Server) -> None:
        server.method("completion/complete", self._complete)

    def capabilities(self, era: str) -> dict[str, Any]:
        return {"completions": {}}

    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass

    def _complete(self, request: RequestContext, params: dict[str, Any]) -> dict[str, Any]:
        argument = _object(params, "argument")
        name = _text(argument, "name", "argument.name")
        typed = _text(argument, "value", "argument.value")[:_MAX_CHARS]
        context = params.get("context") or {}
        known = context.get("arguments") if isinstance(context, dict) else None
        if not isinstance(known, dict):
            known = {}
        pause = self._throttle.wait(request.principal)
        if pause:
            data = {"reason": "busy", "retryAfterMs": round(pause * 1000) + 1}
            raise RpcError(jsonrpc.INTERNAL_ERROR, "Too many requests; try again later", data)
        entry = self._find(_object(params, "ref"))
        values: list[str] = []
        ranked = False
        if entry is not None:
            if name not in _arguments(entry):
                raise _invalid(f"{entry.key} has no argument named {name}")
            fixed = _fixed(entry, name)
            if fixed is not None:
                values = fixed
            elif name in entry.extra.get("asks", ()):
                question = {
                    "argument": name,
                    "value": typed,
                    "arguments": {k: v for k, v in known.items() if isinstance(v, str)},
                }
                try:
                    answer = entry.target.serve(question, request, "complete")
                except ToolError as exc:
                    raise RpcError(jsonrpc.INTERNAL_ERROR, str(exc)) from None
                values, ranked = answer["values"], answer["ranked"]
        found = values if ranked else rank(values, typed)
        shown = found[:MAX_VALUES]
        return {
            "completion": {
                "values": shown,
                "total": len(found),
                "hasMore": len(found) > len(shown),
            }
        }

    def _find(self, ref: dict[str, Any]) -> Entry | None:
        """What the arguments belong to. None if it is known, but has none."""
        self.registry.refresh()
        kind = ref.get("type")
        if kind == "ref/prompt":
            name = _text(ref, "name", "ref.name")
            entry = self.registry.get(PROMPT, name)
            if entry is None:
                raise _invalid(f"Unknown prompt: {name}")
            return entry
        if kind == "ref/resource":
            uri = _text(ref, "uri", "ref.uri")
            entry = self.registry.get(TEMPLATE, uri)
            if entry is None and self.registry.get(RESOURCE, uri) is None:
                raise _invalid(f"Unknown resource template: {uri}")
            return entry
        raise _invalid('"ref.type" must be ref/prompt or ref/resource')


def _arguments(entry: Entry) -> list[str]:
    if entry.kind == PROMPT:
        return [argument["name"] for argument in entry.definition.get("arguments", ())]
    from ..protocol.uri_template import Template

    return list(Template(entry.key).names)


def _fixed(entry: Entry, name: str) -> list[str] | None:
    """The values that are known without asking anybody."""
    listed = entry.extra.get("choices", {}).get(name)
    if listed is not None:
        return list(listed)
    schema = entry.extra.get("arguments", {}).get("properties", {}).get(name, {})
    allowed = schema.get("enum")
    if allowed is None:
        return ["true", "false"] if schema.get("type") == "boolean" else None
    return [str(value) for value in allowed if value is not None]


def rank(values: Iterable[str], typed: str) -> list[str]:
    """Those that fit to what was typed, the best ones first."""
    wanted = fold(typed.strip())
    if not wanted:
        return list(values)
    found = []
    for position, value in enumerate(values):
        text = fold(value)
        if text.startswith(wanted):
            grade = 0
        elif any(word.startswith(wanted) for word in _WORD_ENDS.split(text)):
            grade = 1
        elif wanted in text:
            grade = 2
        elif _in_order(wanted, text):
            grade = 3
        else:
            continue
        found.append((grade, position, value))
    return [value for _, _, value in sorted(found)]


def _in_order(letters: str, text: str) -> bool:
    """Whether the letters appear one after the other, perhaps with gaps."""
    position = 0
    for letter in letters:
        position = text.find(letter, position) + 1
        if not position:
            return False
    return True


def _object(params: dict[str, Any], name: str) -> dict[str, Any]:
    value = params.get(name)
    if not isinstance(value, dict):
        raise _invalid(f'"{name}" must be an object')
    return value


def _text(value: dict[str, Any], name: str, label: str) -> str:
    text = value.get(name)
    if not isinstance(text, str):
        raise _invalid(f'"{label}" must be a string')
    return text


def _invalid(text: str) -> RpcError:
    return RpcError(jsonrpc.INVALID_PARAMS, f"Invalid params: {text}")
