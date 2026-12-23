"""``x-mcp-header``: tool parameters that HTTP clients repeat in headers.

A tool may mark parameters whose values programs between client and server
should see without parsing the body. Servers use this module to check their
tools and incoming headers, clients to build them.
"""

from __future__ import annotations

import re

TYPE_CHECKING = False
if TYPE_CHECKING:
    from typing import Any

KEYWORD = "x-mcp-header"
_TOKEN = re.compile(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+")
_TYPES = ("string", "integer", "boolean")

# Keywords whose value is a schema, a list of schemas or a map of schemas.
# "properties" is missing on purpose: it is the only allowed way to a marker.
_ONE = (
    *("items", "contains", "unevaluatedItems", "additionalProperties", "propertyNames"),
    *("unevaluatedProperties", "not", "if", "then", "else", "contentSchema"),
)
_MANY = ("allOf", "anyOf", "oneOf", "prefixItems")
_NAMED = ("patternProperties", "dependentSchemas", "$defs", "definitions")


class InvalidHeaderMapping(ValueError):
    """The schema uses ``x-mcp-header`` in a way the specification forbids."""


def header_parameters(schema: Any) -> dict[str, tuple[str, ...]]:
    """Map each header name to the path of the parameter it repeats."""
    found: dict[str, tuple[str, ...]] = {}
    seen: set[str] = set()
    # None as a path means: reached through something other than "properties".
    stack: list[tuple[tuple[str, ...] | None, Any]] = [((), schema)]
    while stack:
        path, node = stack.pop()
        if not isinstance(node, dict):
            continue
        if KEYWORD in node:
            name = _check(node, path)
            if name.lower() in seen:
                raise InvalidHeaderMapping(f"two parameters use the header name {name!r}")
            seen.add(name.lower())
            assert path is not None
            found[name] = path
        properties = node.get("properties")
        if isinstance(properties, dict):
            for key, child in properties.items():
                stack.append(((*path, key) if path is not None else None, child))
        for keyword in _ONE:
            stack.append((None, node.get(keyword)))
        for keyword in _MANY:
            children = node.get(keyword)
            if isinstance(children, list):
                stack += [(None, child) for child in children]
        for keyword in _NAMED:
            children = node.get(keyword)
            if isinstance(children, dict):
                stack += [(None, child) for child in children.values()]
    return found


def _check(node: dict[str, Any], path: tuple[str, ...] | None) -> str:
    name = node[KEYWORD]
    if not isinstance(name, str) or _TOKEN.fullmatch(name) is None:
        raise InvalidHeaderMapping(f"{name!r} is not a valid header name")
    if not path:
        raise InvalidHeaderMapping(f"{name!r} marks something that is not a plain parameter")
    if node.get("type") not in _TYPES:
        raise InvalidHeaderMapping(
            f"{name!r} marks a parameter whose type is not string, integer or boolean"
        )
    return name
