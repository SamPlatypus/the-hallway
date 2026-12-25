"""What tools, resources, resource templates and prompts look like.

A definition is a plain dict in the form that the latest protocol version
sends. :func:`check` finds mistakes in it, and :func:`render` leaves out what an
older protocol version does not know.

Handlers of events are here as well, because they come from the same places, have
versions and can be switched off. Clients never hear of them.
"""

from __future__ import annotations

import json

from ..errors import HallwayError
from ..protocol import versions

TYPE_CHECKING = False
if TYPE_CHECKING:
    from typing import Any

    from .schema import Schema

TOOL = "tool"
RESOURCE = "resource"
TEMPLATE = "template"
PROMPT = "prompt"
HANDLER = "handler"

#: These may change something, unless they say that they do not.
CHANGING = frozenset({TOOL, HANDLER})


class Kind:
    """The names that belong to one kind of definition."""

    __slots__ = ("field", "group", "key", "method")

    def __init__(self, key: str, group: str, method: str, field: str) -> None:
        #: The field that identifies a definition.
        self.key = key
        #: What list-changed notifications call it.
        self.group = group
        #: The method that lists it, and the field with the list in the result.
        #: Both are empty if clients cannot see it.
        self.method = method
        self.field = field


KINDS = {
    TOOL: Kind("name", "tools", "tools/list", "tools"),
    RESOURCE: Kind("uri", "resources", "resources/list", "resources"),
    TEMPLATE: Kind("uriTemplate", "resources", "resources/templates/list", "resourceTemplates"),
    PROMPT: Kind("name", "prompts", "prompts/list", "prompts"),
    HANDLER: Kind("name", "handlers", "", ""),
}

#: Definitions are read by a model with little room, so this is plenty.
MAX_DEFINITION_BYTES = 64 * 1024

_TEXT = {"type": "string", "minLength": 1}
_COMMON: dict[str, Any] = {
    "name": _TEXT,
    "title": _TEXT,
    "description": {"type": "string"},
    "icons": {
        "type": "array",
        "items": {
            "type": "object",
            "properties": {
                "src": {"type": "string", "format": "uri"},
                "mimeType": _TEXT,
                "sizes": {"type": "array", "items": _TEXT},
                "theme": {"enum": ["light", "dark"]},
            },
            "required": ["src"],
            "additionalProperties": False,
        },
    },
    "_meta": {"type": "object"},
}
_RESOURCE: dict[str, Any] = {
    **_COMMON,
    "mimeType": _TEXT,
    "annotations": {
        "type": "object",
        "properties": {
            "audience": {"type": "array", "items": {"enum": ["user", "assistant"]}},
            "priority": {"type": "number", "minimum": 0, "maximum": 1},
            "lastModified": {"type": "string", "format": "date-time"},
        },
        "additionalProperties": False,
    },
}


def _object(required: list[str], properties: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "object",
        "required": required,
        "properties": properties,
        "additionalProperties": False,
    }


_SHAPES = {
    TOOL: _object(
        ["name", "inputSchema"],
        {
            **_COMMON,
            "name": {"type": "string", "pattern": "^[A-Za-z0-9_.-]{1,128}$"},
            "inputSchema": {
                "type": "object",
                "required": ["type"],
                "properties": {"type": {"const": "object"}},
            },
            "outputSchema": {"type": "object"},
            "annotations": {
                "type": "object",
                "properties": {
                    "title": _TEXT,
                    "readOnlyHint": {"type": "boolean"},
                    "destructiveHint": {"type": "boolean"},
                    "idempotentHint": {"type": "boolean"},
                    "openWorldHint": {"type": "boolean"},
                },
                "additionalProperties": False,
            },
        },
    ),
    RESOURCE: _object(
        ["uri", "name"],
        {
            **_RESOURCE,
            "uri": {"type": "string", "format": "uri"},
            "size": {"type": "integer", "minimum": 0},
        },
    ),
    TEMPLATE: _object(["uriTemplate", "name"], {**_RESOURCE, "uriTemplate": _TEXT}),
    PROMPT: _object(
        ["name"],
        {
            **_COMMON,
            "arguments": {
                "type": "array",
                "items": _object(
                    ["name"],
                    {
                        "name": _TEXT,
                        "title": _TEXT,
                        "description": {"type": "string"},
                        "required": {"type": "boolean"},
                    },
                ),
            },
        },
    ),
}
_SHAPES[HANDLER] = _object(
    ["name", "events", "inputSchema"],
    {
        "name": _TEXT,
        "description": {"type": "string"},
        "events": {"type": "array", "items": _TEXT, "minItems": 1},
        "inputSchema": _SHAPES[TOOL]["properties"]["inputSchema"],
    },
)
_compiled: dict[str, Schema] = {}


class DefinitionError(HallwayError):
    """A definition is wrong. The message says what and where."""


def check_shape(kind: str, definition: Any) -> str:
    """Raise :class:`DefinitionError` if fields are wrong. Returns a label."""
    from .schema import Schema

    if kind not in KINDS:
        raise DefinitionError(f"unknown kind of definition {kind!r}")
    if kind not in _compiled:
        _compiled[kind] = Schema(_SHAPES[kind])
    problems = _compiled[kind].problems(definition)
    key = definition.get(KINDS[kind].key) if isinstance(definition, dict) else None
    label = f"{kind} {key!r}" if key else f"a {kind}"
    if problems:
        raise DefinitionError(f"{label}: " + "; ".join(str(problem) for problem in problems))
    return label


def check(kind: str, definition: dict[str, Any]) -> dict[str, Any]:
    """Return an independent copy of a definition if it is correct."""
    from .headers import InvalidHeaderMapping, header_parameters
    from .schema import Schema, SchemaError

    label = check_shape(kind, definition)
    try:
        text = json.dumps(definition, allow_nan=False)
    except (TypeError, ValueError, RecursionError) as exc:
        raise DefinitionError(f"{label}: cannot be written as JSON: {exc}") from None
    if len(text) > MAX_DEFINITION_BYTES:
        raise DefinitionError(f"{label}: is larger than {MAX_DEFINITION_BYTES // 1024} KiB")
    for field in ("inputSchema", "outputSchema"):
        if field in definition:
            try:
                Schema(definition[field])
            except SchemaError as exc:
                raise DefinitionError(f"{label}: {field}: {exc}") from None
    if kind == TOOL:
        try:
            header_parameters(definition["inputSchema"])
        except InvalidHeaderMapping as exc:
            raise DefinitionError(f"{label}: inputSchema: {exc}") from None
    elif kind == TEMPLATE:
        from ..protocol.uri_template import Template, TemplateError

        try:
            Template(definition["uriTemplate"])
        except TemplateError as exc:
            raise DefinitionError(f"{label}: {exc}") from None
    elif kind == PROMPT:
        names = [argument["name"] for argument in definition.get("arguments", ())]
        for name in names:
            if names.count(name) > 1:
                raise DefinitionError(f"{label}: the argument {name!r} is defined twice")
    copy: dict[str, Any] = json.loads(text)
    return copy


# The version that introduced a field, where that was not the first one.
_SINCE = {
    "title": "2025-06-18",
    "icons": "2025-11-25",
    "_meta": "2025-06-18",
    "outputSchema": "2025-06-18",
}


def render(kind: str, definition: dict[str, Any], version: str) -> dict[str, Any]:
    """A definition as a client with this protocol version expects it."""
    if version in versions.MODERN_VERSIONS:
        return definition
    rendered = {
        field: value
        for field, value in definition.items()
        if versions.at_least(version, _SINCE.get(field, version))
    }
    if kind == TOOL:
        if version == "2024-11-05":
            rendered.pop("annotations", None)
        if not has_object_output(definition):
            rendered.pop("outputSchema", None)
    elif kind == PROMPT and "arguments" in rendered and version < "2025-06-18":
        rendered["arguments"] = [
            {field: value for field, value in argument.items() if field != "title"}
            for argument in rendered["arguments"]
        ]
    return rendered


def has_object_output(definition: dict[str, Any]) -> bool:
    """Whether structured output is an object, as legacy versions demand."""
    schema = definition.get("outputSchema")
    return isinstance(schema, dict) and schema.get("type") == "object"
