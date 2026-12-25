"""Putting right what small language models get wrong.

A model with a few billion parameters picks the right tool more often than it
gets every type right: it sends ``"5"`` for a number, ``"true"`` for a yes, or
one text where a list is expected. Asking it to try again takes seconds on a
phone and often leads to the same mistake. So if arguments do not match the
schema, the server first looks for an interpretation that does.

Only the form changes, never the meaning: nothing is invented, and a value for
which there is more than one reading is left alone.
"""

from __future__ import annotations

import json
import re

TYPE_CHECKING = False
if TYPE_CHECKING:
    from typing import Any

    Object = dict[str, Any]

_INTEGER = re.compile(r"\s*[-+]?\d{1,15}(\.0+)?\s*")
_NUMBER = re.compile(r"\s*[-+]?(\d+\.?\d*|\.\d+)([eE][-+]?\d{1,3})?\s*")
_BOOLEANS = {"true": True, "yes": True, "on": True, "false": False, "no": False, "off": False}
_NOTHING = ("null", "none", "")
#: Models sometimes put all arguments into one of these.
_WRAPPERS = ("arguments", "parameters", "params", "args", "input", "kwargs")
_MAX_DEPTH = 10


def repair(arguments: Object, schema: Object) -> Object:
    """Return arguments that are more likely to match. May change nothing."""
    properties = schema.get("properties")
    if isinstance(properties, dict) and len(arguments) == 1:
        [(name, inner)] = arguments.items()
        if name in _WRAPPERS and name not in properties:
            if isinstance(inner, str):
                inner = _parsed(inner, dict)
            if isinstance(inner, dict):
                arguments = inner
    fixed = _fix(arguments, schema, schema, 0)
    return fixed if isinstance(fixed, dict) else arguments


def _fix(value: Any, schema: Any, root: Object, depth: int) -> Any:
    if not isinstance(schema, dict) or depth > _MAX_DEPTH:
        return value
    reference = schema.get("$ref")
    if isinstance(reference, str) and reference.startswith("#/$defs/"):
        definitions = root.get("$defs")
        target = definitions.get(reference[8:]) if isinstance(definitions, dict) else None
        return _fix(value, target, root, depth + 1)
    if isinstance(schema.get("enum"), list):
        return _choose(value, schema["enum"])
    types = types_of(schema)
    if types and not any(_is(value, name) for name in types):
        value = _convert(value, types)
    if isinstance(value, dict) and isinstance(schema.get("properties"), dict):
        return _fix_object(value, schema, root, depth)
    if isinstance(value, list) and isinstance(schema.get("items"), dict):
        return [_fix(item, schema["items"], root, depth + 1) for item in value]
    return value


def _fix_object(value: Object, schema: Object, root: Object, depth: int) -> Object:
    properties = schema["properties"]
    required = schema.get("required")
    required = required if isinstance(required, list) else []
    by_plain_name: dict[str, list[str]] = {}
    for name in properties:
        by_plain_name.setdefault(_plain(name), []).append(name)
    fixed: Object = {}
    for given, item in value.items():
        name = given
        if name not in properties:
            similar = by_plain_name.get(_plain(name), [])
            if len(similar) == 1 and similar[0] not in value:
                name = similar[0]
        wanted = properties.get(name)
        if name not in required and _is_empty(item, wanted):
            continue  # the model wants to say that there is nothing
        fixed[name] = _fix(item, wanted, root, depth + 1)
    return fixed


def _is_empty(item: Any, schema: Any) -> bool:
    """Whether a value stands for "not given" in an optional parameter."""
    if not isinstance(schema, dict):
        return False
    types = types_of(schema)
    if item is None:
        return bool(types) and "null" not in types
    nothing = isinstance(item, str) and item.strip().lower() in _NOTHING
    allowed = schema.get("enum")
    if isinstance(allowed, list):
        return nothing and item not in allowed
    return nothing and bool(types) and "string" not in types and "null" not in types


def types_of(schema: Object) -> list[str]:
    """The types that a value may have. Empty if everything is allowed."""
    types = schema.get("type")
    if isinstance(types, str):
        return [types]
    if isinstance(types, list):
        return [name for name in types if isinstance(name, str)]
    if isinstance(schema.get("anyOf"), list):
        found = [types_of(choice) for choice in schema["anyOf"] if isinstance(choice, dict)]
        return [name for names in found for name in names] if all(found) else []
    return []


def _is(value: Any, name: str) -> bool:
    if isinstance(value, bool) or value is None:
        return name == ("null" if value is None else "boolean")
    if isinstance(value, (int, float)):
        return name == "number" or (name == "integer" and value == int(value))
    return isinstance(value, {"string": str, "array": list, "object": dict}.get(name, ()))


def _convert(value: Any, types: list[str]) -> Any:
    """Change the type of a value, if there is an obvious way."""
    if isinstance(value, str):
        text = value.strip()
        if "integer" in types and _INTEGER.fullmatch(text):
            return int(float(text)) if "." in text else int(text)
        if "number" in types and _NUMBER.fullmatch(text):
            return float(text)
        if "boolean" in types and text.lower() in _BOOLEANS:
            return _BOOLEANS[text.lower()]
        if "null" in types and text.lower() in _NOTHING:
            return None
        for name, kind in (("array", list), ("object", dict)):
            if name in types:
                parsed = _parsed(text, kind)
                if parsed is not None:
                    return parsed
    elif "string" in types and isinstance(value, (int, float)):
        return json.dumps(value)
    elif "boolean" in types and value in (0, 1):
        return bool(value)
    if "array" in types and value is not None:
        return [value]
    return value


def _parsed(text: str, kind: type) -> Any:
    """The JSON value in a text, if it is of the right kind."""
    if text[:1] not in ("[", "{"):
        return None
    try:
        value = json.loads(text)
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, kind) else None


def _choose(value: Any, choices: list[Any]) -> Any:
    """Find the choice that differs only in its spelling."""
    if value in choices:
        return value
    if isinstance(value, str):
        similar = [choice for choice in choices if _plain(str(choice)) == _plain(value)]
    else:
        similar = [choice for choice in choices if choice == json.dumps(value)]
    return similar[0] if len(similar) == 1 else value


def _plain(name: str) -> str:
    return "".join(letter for letter in name.lower() if letter.isalnum())
