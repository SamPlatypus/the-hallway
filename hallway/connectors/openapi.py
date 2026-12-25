"""Turns the OpenAPI description of a web service into requests for :mod:`.web`.

Many services have one, for example everything that is written with FastAPI. It says
which requests there are, with their parameters and the shape of their bodies.
"""

from __future__ import annotations

import re

from ..errors import ToolError

TYPE_CHECKING = False
if TYPE_CHECKING:
    from typing import Any

    Object = dict[str, Any]

_METHODS = ("get", "post", "put", "patch", "delete")
#: More than these would not help anybody.
MAX_REQUESTS = 200
#: A schema that contains itself is written out this many times.
_MAX_DEPTH = 6
#: What can stay in a schema. Examples and the like only take room.
_USEFUL = """
    type description enum const default format items properties required additionalProperties
    minimum maximum exclusiveMinimum exclusiveMaximum multipleOf minLength maxLength pattern
    minItems maxItems uniqueItems anyOf oneOf allOf
"""


def requests_in(document: Any) -> dict[str, Object]:
    """All requests that a document describes, by name. Raises :class:`ToolError`."""
    if not isinstance(document, dict) or not isinstance(document.get("paths"), dict):
        raise ToolError("this is not an OpenAPI document")
    if "openapi" not in document:
        raise ToolError("the OpenAPI document is older than version 3, which cannot be used")
    found: dict[str, Object] = {}
    for path, operations in document["paths"].items():
        if not isinstance(operations, dict):
            continue
        for method in _METHODS:
            operation = operations.get(method)
            if isinstance(operation, dict) and len(found) < MAX_REQUESTS:
                shared = operations.get("parameters") or []
                request = _Reader(document).read(method, path, operation, shared)
                name = _unique(_name(method, path, operation), found)
                found[name] = request
    return found


def _name(method: str, path: str, operation: Object) -> str:
    given = str(operation.get("operationId") or "")
    # FastAPI appends the path and the method to the name of the function.
    ending = re.sub(r"\W", "_", path) + f"_{method}"
    # Models like to write "_" instead of "-", so there is none in a name of our own.
    name = given.removesuffix(ending) or given or f"{method}_{path}".replace("-", "_")
    return re.sub(r"_+", "_", re.sub(r"[^A-Za-z0-9_.-]", "_", name)).strip("_")[:64] or method


def _unique(name: str, others: Object) -> str:
    chosen, number = name, 1
    while chosen in others:
        number += 1
        chosen = f"{name}_{number}"
    return chosen


class _Reader:
    """Reads one operation."""

    def __init__(self, document: Object) -> None:
        self._document = document
        self._arguments: Object = {}

    def read(self, method: str, path: str, operation: Object, shared: list[Any]) -> Object:
        places = {}
        query = []
        headers = {}
        parameters = {}
        for each in (*shared, *(operation.get("parameters") or [])):
            parameter = self._look_up(each)
            if isinstance(parameter, dict) and isinstance(parameter.get("name"), str):
                parameters[parameter["name"], parameter.get("in")] = parameter
        for (name, where), parameter in parameters.items():
            if where == "path":
                places[name] = self._add(name, parameter, True)
            elif where == "query":
                query.append(f"{name}={self._add(name, parameter)}")
            elif where == "header" and parameter.get("required"):
                headers[name] = self._add(name, parameter)
        # Names such as "user-id" cannot be the name of a place.
        target = re.sub(r"\{([^{}]+)\}", lambda m: places.get(m[1]) or "{" + m[1] + "}", path)
        request: Object = {
            "request": f"{method.upper()} {target}" + (f"?{'&'.join(query)}" if query else ""),
            "description": _shorten(operation.get("summary"), operation.get("description")),
            **self._body(operation),
        }
        if headers:
            request["headers"] = headers
        request["arguments"] = self._arguments
        return request

    def _add(self, name: str, about: Object, required: bool = False) -> str:
        """Make an argument of something. Returns the place for it."""
        clean = re.sub(r"\W", "_", name, flags=re.ASCII).lstrip("_") or "value"
        if clean[0].isdigit():
            clean = f"_{clean}"
        chosen = _unique(clean, self._arguments)
        schema = self._simple(about.get("schema") or {}, 0)
        text = _shorten(about.get("description"), schema.get("description"))
        if text:
            schema["description"] = text
        self._arguments[chosen] = {**schema, "required": required or bool(about.get("required"))}
        return f"{{{chosen}}}"

    def _body(self, operation: Object) -> Object:
        body = self._look_up(operation.get("requestBody") or {})
        kinds = body.get("content") or {}
        for kind, how in (("json", "json"), ("x-www-form-urlencoded", "form"), ("text", "text")):
            content = next((value for key, value in kinds.items() if kind in key), None)
            if content is None:
                continue
            schema = self._look_up(content.get("schema") or {})
            fields = schema.get("properties")
            if how != "text" and isinstance(fields, dict) and fields:
                needed = schema.get("required") or ()
                return {
                    how: {
                        name: self._add(name, {"schema": each, "required": name in needed})
                        for name, each in fields.items()
                    }
                }
            place = self._add("body", {"schema": schema, "required": body.get("required")})
            return {"json" if how == "form" else how: place}
        return {}

    def _look_up(self, value: Any) -> Any:
        """Follow a reference to another part of the document."""
        for _ in range(_MAX_DEPTH):
            reference = value.get("$ref") if isinstance(value, dict) else None
            if not isinstance(reference, str) or not reference.startswith("#/"):
                break
            value = self._document
            for step in reference[2:].split("/"):
                name = step.replace("~1", "/").replace("~0", "~")
                value = value.get(name) if isinstance(value, dict) else None
        return value if value is not None else {}

    def _simple(self, schema: Any, depth: int) -> Object:
        """The schema without references, and in the dialect that everybody knows today."""
        schema = self._look_up(schema)
        if not isinstance(schema, dict) or depth > _MAX_DEPTH:
            return {}
        useful = _USEFUL.split()
        found = {key: value for key, value in schema.items() if key in useful}
        if isinstance(found.get("properties"), dict):
            found["properties"] = {
                name: self._simple(each, depth + 1) for name, each in found["properties"].items()
            }
        for key in ("items", "additionalProperties"):
            if isinstance(found.get(key), dict):
                found[key] = self._simple(found[key], depth + 1)
        for key in ("anyOf", "oneOf", "allOf"):
            if isinstance(found.get(key), list):
                found[key] = [self._simple(each, depth + 1) for each in found[key]]
        # Version 3.0 has its own ways for these.
        if schema.get("nullable") and isinstance(found.get("type"), str):
            found["type"] = [found["type"], "null"]
            if "enum" in found and None not in found["enum"]:
                found["enum"] = [*found["enum"], None]
        for key, limit in (("exclusiveMinimum", "minimum"), ("exclusiveMaximum", "maximum")):
            if isinstance(found.get(key), bool) and found.pop(key) and limit in found:
                found[key] = found.pop(limit)
        return found


def _shorten(*texts: Any) -> str:
    """The first text there is, without what a model does not need."""
    text = next((str(each).strip() for each in texts if each), "")
    text = text.split("\n\n")[0]
    return text if len(text) <= 300 else text[:299].rstrip() + "…"
