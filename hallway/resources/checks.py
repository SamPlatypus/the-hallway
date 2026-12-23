"""Checking what takes the place of the variables in an address."""

from __future__ import annotations

from ..errors import RpcError
from ..protocol import jsonrpc

TYPE_CHECKING = False
if TYPE_CHECKING:
    from typing import Any

    from ..registry.registry import Entry


#: What people write in addresses for true and false. "?all" is short for "?all=1".
_FLAGS = {"": True, "1": True, "yes": True, "on": True, "0": False, "no": False, "off": False}


def leads_elsewhere(text: str) -> bool:
    """Whether a text could lead out of a folder if it was used as a path."""
    return text.startswith(("/", "~")) or "\0" in text or ".." in text.split("/")


def texts(value: Any) -> list[str]:
    """All texts in the value of a variable: one, a list or a dict of them."""
    if isinstance(value, dict):
        return list(value.values())
    return value if isinstance(value, list) else [value]


def check_values(entry: Entry, uri: str, values: dict[str, Any]) -> dict[str, Any]:
    """Return the values if they are allowed, in the types that the schema demands.

    Everything in an address is text. ``"5"`` becomes a number if one is needed.
    """
    if not entry.extra.get("any_text"):
        for name, value in values.items():
            if any(leads_elsewhere(text) for text in texts(value)):
                raise _refused(uri, [f"{name} must not lead out of its folder"])
    if "arguments" not in entry.extra:
        return values
    from ..tools.repair import repair

    schema = entry.schema("arguments")
    properties = entry.extra["arguments"].get("properties", {})
    values = {
        name: _FLAGS.get(value.lower(), value)
        if isinstance(value, str) and properties.get(name, {}).get("type") == "boolean"
        else value
        for name, value in values.items()
    }
    repaired = repair(values, entry.extra["arguments"]) if schema.problems(values) else values
    problems = schema.problems(repaired)
    if problems:
        raise _refused(uri, problems)
    return repaired


def _refused(uri: str, problems: list[Any]) -> RpcError:
    text = "; ".join(str(problem) for problem in problems)
    return RpcError(jsonrpc.INVALID_PARAMS, f"{uri} cannot be read: {text}", {"uri": uri})
