"""References within a document, such as ``{"$ref": "#/$defs/Node"}``."""

from __future__ import annotations

TYPE_CHECKING = False
if TYPE_CHECKING:
    from typing import Any

#: A reference can lead to another one. In a circle, there is no end.
_MAX_STEPS = 10


def look_up(reference: Any, document: Any) -> Any:
    """What a reference means. None if it leads nowhere, or out of the document."""
    if not isinstance(reference, str) or not reference.startswith("#"):
        return None
    if "%" in reference:
        from urllib.parse import unquote

        reference = unquote(reference)
    anchor, *steps = reference[1:].split("/")
    if anchor:
        return None
    for step in steps:
        key = step.replace("~1", "/").replace("~0", "~")
        if isinstance(document, dict):
            document = document.get(key)
        elif isinstance(document, list) and key.isdecimal() and int(key) < len(document):
            document = document[int(key)]
        else:
            return None
    return document


def follow(schema: Any, document: Any) -> Any:
    """The schema itself, or the one that it only refers to. None if that is nowhere."""
    for _ in range(_MAX_STEPS):
        reference = schema.get("$ref") if isinstance(schema, dict) else None
        if not isinstance(reference, str):
            return schema
        schema = look_up(reference, document)
    return None
