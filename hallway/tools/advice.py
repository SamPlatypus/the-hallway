"""What makes a tool hard to use for a small language model."""

from __future__ import annotations

import json

TYPE_CHECKING = False
if TYPE_CHECKING:
    from typing import Any

MAX_PARAMETERS = 6
MAX_DESCRIPTION_CHARS = 400


def tokens(definition: dict[str, Any]) -> int:
    """About how much of a model's memory a tool takes up in every conversation."""
    shown = {
        "name": definition["name"],
        "description": definition.get("description", ""),
        "parameters": definition["inputSchema"],
    }
    return round(len(json.dumps(shown, ensure_ascii=False)) / 3.5)


def advice(definition: dict[str, Any]) -> list[str]:
    """Hints for the author of a tool. None of them is an error."""
    found = []
    name = definition["name"]
    if name.lower() != name or len(name) > 40:
        found.append("Models remember short names in lower case best, such as read_note.")
    description = definition.get("description", "")
    if not description:
        found.append(
            "It has no description. The model decides by that whether to use the tool; "
            "a docstring of one sentence is enough."
        )
    elif len(description) > MAX_DESCRIPTION_CHARS:
        found.append(
            f"Its description has {len(description)} characters. The model reads it with every "
            "message, so say only what helps to decide when and how to use the tool."
        )
    schema = definition["inputSchema"]
    parameters = schema.get("properties", {})
    if len(parameters) > MAX_PARAMETERS:
        found.append(
            f"It has {len(parameters)} parameters. Small models forget or mix them up; "
            "two simple tools work better than one with many options."
        )
    silent = [
        name
        for name, parameter in parameters.items()
        if not (isinstance(parameter, dict) and parameter.get("description"))
    ]
    if silent:
        found.append(f"Without a description: {', '.join(silent)}.")
    nested = [name for name, parameter in parameters.items() if _is_nested(parameter)]
    if nested:
        found.append(f"Small models often get nested parameters wrong: {', '.join(nested)}.")
    hints = definition.get("annotations", {})
    if "readOnlyHint" not in hints and "destructiveHint" not in hints:
        found.append(
            "Say whether it changes anything, with read_only=True or destructive=False. "
            "Otherwise apps have to assume the worst and ask the user every time."
        )
    return found


def _is_nested(parameter: Any) -> bool:
    if not isinstance(parameter, dict):
        return False
    if parameter.get("type") == "object" or "$ref" in parameter:
        return True
    return _is_nested(parameter.get("items"))
