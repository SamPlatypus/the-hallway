"""Suggestions for the arguments of prompts and resource templates.

A person who fills in an argument gets a list to choose from. It is written
down (``choices={"size": ["small", "large"]}``), follows from the type hint, or
comes from a function::

    def cities(value: str) -> list[str]: ...          # looks for what was typed
    def streets(city: str) -> list[str]: ...          # depends on another argument
    def names() -> list[str]: ...                     # the server picks what fits
"""

from __future__ import annotations

from .item import finish

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping
    from typing import Any

    from .context import Context

    Choices = Mapping[str, Iterable[Any] | Callable[..., Any]]

#: More than this many suggestions are never looked at.
MAX_VALUES = 1000


def describe(choices: Choices, names: Iterable[str], label: str) -> dict[str, Any]:
    """The part of the choices that the server can use without asking again."""
    known = list(names)
    fixed = {}
    asked = []
    for name, values in choices.items():
        if name not in known:
            raise TypeError(f"{label}: choices for {name!r}, but there are only {known}")
        if callable(values):
            asked.append(name)
        else:
            fixed[name] = [_text(value) for value in values]
    found: dict[str, Any] = {}
    if fixed:
        found["choices"] = fixed
    if asked:
        found["asks"] = asked
    return found


def ask(function: Callable[..., Any], params: dict[str, Any], context: Context) -> dict[str, Any]:
    """Let a function suggest values. It gets only what it has parameters for."""
    from .hints import names_of

    names, required = names_of(function)
    known: dict[str, Any] = {**params["arguments"], "value": params["value"], "ctx": context}
    if not required <= known.keys():
        return {"values": [], "ranked": True}  # it depends on what is not chosen yet
    values = finish(function(**{name: known[name] for name in names if name in known}))
    found = []
    for value in values or ():
        found.append(_text(value))
        if len(found) == MAX_VALUES:
            break
    return {"values": found, "ranked": "value" in names}


def _text(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if hasattr(value, "value") and hasattr(type(value), "__members__"):  # an Enum
        value = value.value
    return str(value)
