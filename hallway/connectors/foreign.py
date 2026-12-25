"""Makes what another MCP server sends fit for being passed on.

Not every server follows the protocol to the letter, and some speak a version with
other fields. One strange tool must not keep us from using the others, and one
strange answer must not break the connection to our own client.
"""

from __future__ import annotations

import json
import re

from ..protocol import versions
from ..registry.definitions import PROMPT, RESOURCE, TEMPLATE, TOOL, DefinitionError, check

TYPE_CHECKING = False
if TYPE_CHECKING:
    from typing import Any

    Object = dict[str, Any]

#: Room for the name of the connector in front of the name of a tool.
_MAX_NAME = 128 - 41
_NAME = re.compile(r"[^A-Za-z0-9_.-]")
#: The fields that our own clients can be told about.
_FIELDS = {
    TOOL: "name title description icons inputSchema outputSchema annotations _meta",
    RESOURCE: "uri name title description icons mimeType size annotations _meta",
    TEMPLATE: "uriTemplate name title description icons mimeType annotations _meta",
    PROMPT: "name title description icons arguments _meta",
}
#: What to leave out, step by step, until a definition passes the checks.
_LESS: tuple[tuple[str, ...], ...] = (
    (),
    ("outputSchema",),
    ("outputSchema", "title", "icons", "annotations", "_meta", "size"),
)
_HINTS = ("readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint")


def definition(kind: str, given: Any, via: list[str]) -> Object:
    """A definition of another server, in the form of our own.

    ``via`` are the servers it has passed so far. Raises :class:`DefinitionError`
    if nothing can be done.
    """
    if not isinstance(given, dict):
        raise DefinitionError("is not an object")
    names = _FIELDS[kind].split()
    kept = {name: given[name] for name in names if given.get(name) is not None}
    if kind == TOOL:
        execution = given.get("execution")
        if isinstance(execution, dict) and execution.get("taskSupport") == "required":
            raise DefinitionError("can only be used as a task, which Hallway does not know")
        schema = kept.get("inputSchema") or {}
        kept["inputSchema"] = {"type": "object", **schema} if isinstance(schema, dict) else schema
        hints = kept.pop("annotations", None)
        if isinstance(hints, dict):
            known = {name: hints[name] for name in _HINTS if isinstance(hints.get(name), bool)}
            if isinstance(hints.get("title"), str):
                known["title"] = hints["title"]
            kept["annotations"] = known
    if kind in (TOOL, PROMPT):
        kept["name"] = _NAME.sub("_", str(kept.get("name", "")))[:_MAX_NAME]
    elif not kept.get("name"):
        kept["name"] = str(given.get("uri") or given.get("uriTemplate"))
    meta = kept.get("_meta")
    kept["_meta"] = {**(meta if isinstance(meta, dict) else {}), versions.META_VIA: via}
    problem: DefinitionError | None = None
    for left_out in _LESS:
        attempt = {name: value for name, value in kept.items() if name not in left_out}
        if left_out and "_meta" in left_out:
            attempt["_meta"] = {versions.META_VIA: via}
        try:
            return check(kind, attempt)
        except DefinitionError as exc:
            problem = problem or exc
    assert problem is not None
    raise problem


def passed(given: Any) -> list[str]:
    """The servers through which a definition has come, apart from the one that sent it."""
    via = versions.raw_meta(given).get(versions.META_VIA)
    return [each for each in via if isinstance(each, str)] if isinstance(via, list) else []


# -- results -------------------------------------------------------------


def tool_result(given: Object) -> Object:
    """A ``CallToolResult`` in which everything has the type that it should have."""
    content = given.get("content")
    found: Object = {
        "content": [block(each) for each in content] if isinstance(content, list) else [],
        "isError": given.get("isError") is True,
    }
    if "structuredContent" in given:
        found["structuredContent"] = given["structuredContent"]
        if not found["content"]:
            text = json.dumps(given["structuredContent"], ensure_ascii=False)
            found["content"] = [{"type": "text", "text": text}]
    elif isinstance(given.get("toolResult"), (str, dict, list)):  # before November 2024
        value = given["toolResult"]
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        found["content"] = [{"type": "text", "text": text}]
    meta = {
        key: value
        for key, value in versions.raw_meta(given).items()
        if not key.startswith(versions.META_PREFIX)
    }
    return {**found, "_meta": meta} if meta else found


def block(given: Any) -> Object:
    """A content block. What makes no sense becomes a text, so nothing is lost."""
    if isinstance(given, dict):
        kind = given.get("type")
        if kind == "text" and isinstance(given.get("text"), str):
            return _plain(given, "text")
        if kind in ("image", "audio") and isinstance(given.get("data"), str):
            return {**_plain(given, "data", "mimeType"), "mimeType": _text(given, "mimeType")}
        if kind == "resource_link" and isinstance(given.get("uri"), str):
            names = _FIELDS[RESOURCE].split()
            link = {name: given[name] for name in names if given.get(name) is not None}
            return {"type": kind, **link, "name": _text(given, "name") or given["uri"]}
        if kind == "resource":
            inside = piece(given.get("resource"))
            if inside is not None:
                return {**_plain(given), "resource": inside}
    text = json.dumps(given, ensure_ascii=False)
    return {"type": "text", "text": text}


def piece(given: Any, uri: str = "") -> Object | None:
    """One of the ``contents`` of a resource, or None if there is nothing in it."""
    if not isinstance(given, dict):
        return None
    found = {"uri": _text(given, "uri") or uri}
    if isinstance(given.get("mimeType"), str):
        found["mimeType"] = given["mimeType"]
    for field in ("text", "blob"):
        if isinstance(given.get(field), str):
            return {**found, field: given[field]}
    return None


def message(given: Any) -> list[Object]:
    """One of the messages of a prompt. Several, if it has more than one block."""
    if not isinstance(given, dict):
        return []
    role = "assistant" if given.get("role") == "assistant" else "user"
    content = given.get("content")
    if isinstance(content, str):
        content = {"type": "text", "text": content}
    parts = content if isinstance(content, list) else [content]
    return [{"role": role, "content": block(part)} for part in parts if part is not None]


def links_in(blocks: list[Object]) -> list[str]:
    """The addresses that a result mentions. They need not be in any list."""
    return [each["uri"] for each in blocks if each["type"] == "resource_link"]


def _plain(given: Object, *names: str) -> Object:
    found = {"type": given["type"], **{name: given[name] for name in names if name in given}}
    for name in ("annotations", "_meta"):
        if isinstance(given.get(name), dict):
            found[name] = given[name]
    return found


def _text(given: Object, name: str) -> str:
    value = given.get(name)
    return value if isinstance(value, str) else ""
