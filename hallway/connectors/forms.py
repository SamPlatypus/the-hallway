"""Texts with places for the arguments of a tool: ``PUT /light/{room}``.

This is all that somebody has to learn who makes a tool out of a program or a
request without writing code:

- ``{room}`` is the value of the argument ``room``.
- ``{loud:--volume=100}`` is the text after the colon if ``loud`` is true, and
  nothing at all otherwise.
- ``{{room}}`` stands for ``{room}`` itself. Braces with anything else inside need
  no care.
"""

from __future__ import annotations

import json
import re

from ..errors import ConfigError

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping
    from typing import Any

_PLACE = re.compile(r"\{\{(\w+)\}\}|\{([A-Za-z_]\w*)(?::([^{}]*))?\}")


class _Missing:
    def __repr__(self) -> str:
        return "MISSING"


#: Stands for an argument that was not given.
MISSING: Any = _Missing()


class Place:
    """A place for an argument."""

    __slots__ = ("name", "text")

    def __init__(self, name: str, text: str | None) -> None:
        self.name = name
        #: What to write if the argument is true, if that is all it is about.
        self.text = text


class Form:
    """A text with places."""

    __slots__ = ("parts", "text")

    def __init__(self, text: str) -> None:
        self.text = text
        self.parts: list[str | Place] = []
        start = 0
        for match in _PLACE.finditer(text):
            if match.start() > start:
                self.parts.append(text[start : match.start()])
            literal, name, own = match.groups()
            self.parts.append(f"{{{literal}}}" if literal else Place(name, own))
            start = match.end()
        if start < len(text) or not self.parts:
            self.parts.append(text[start:])

    def __repr__(self) -> str:
        return f"<Form {self.text!r}>"

    @property
    def places(self) -> list[Place]:
        return [part for part in self.parts if isinstance(part, Place)]

    @property
    def only(self) -> Place | None:
        """The place, if the text consists of nothing else."""
        first = self.parts[0]
        return first if len(self.parts) == 1 and isinstance(first, Place) else None

    def fill(self, values: Mapping[str, Any], write: Callable[[str], str] = str) -> str | None:
        """The text with the values, or None if one of them was not given.

        ``write`` makes a value fit into the text, such as by quoting it.
        """
        found = []
        for part in self.parts:
            if isinstance(part, str):
                found.append(part)
            elif part.text is not None:
                found.append(part.text if values.get(part.name) else "")
            else:
                value = values.get(part.name, MISSING)
                if value is MISSING or value is None:
                    return None
                found.append(write(as_text(value)))
        return "".join(found)


def as_text(value: Any) -> str:
    """How a value looks in the middle of a text."""
    if isinstance(value, str):
        return value
    if isinstance(value, float) and value.is_integer():
        value = int(value)  # a model that writes 5.0 means 5
    if isinstance(value, list) and all(isinstance(each, (str, int, float)) for each in value):
        return ",".join(map(as_text, value))
    return json.dumps(value, ensure_ascii=False)


# -- places inside of lists and objects ----------------------------------


def compiled(value: Any) -> Any:
    """The same value with a :class:`Form` in place of every text."""
    if isinstance(value, str):
        return Form(value)
    if isinstance(value, dict):
        return {key: compiled(each) for key, each in value.items()}
    return [compiled(each) for each in value] if isinstance(value, list) else value


def filled(value: Any, values: Mapping[str, Any]) -> Any:
    """What :func:`compiled` returned, with values. What is missing is left out.

    A place that is alone in its text keeps the type of the value: a number
    stays a number.
    """
    if isinstance(value, Form):
        place = value.only
        if place is not None and place.text is None:
            found = values.get(place.name, MISSING)
            return MISSING if found is None else found
        text = value.fill(values)
        return MISSING if text is None else text
    if isinstance(value, dict):
        pairs = ((key, filled(each, values)) for key, each in value.items())
        return {key: each for key, each in pairs if each is not MISSING}
    if isinstance(value, list):
        return [each for each in (filled(each, values) for each in value) if each is not MISSING]
    return value


def forms_in(value: Any) -> list[Form]:
    """All texts in what :func:`compiled` returned."""
    if isinstance(value, Form):
        return [value]
    inner: Iterable[Any] = value.values() if isinstance(value, dict) else value
    if not isinstance(value, (dict, list)):
        return []
    return [form for each in inner for form in forms_in(each)]


# -- arguments -----------------------------------------------------------


class Arguments:
    """What a tool wants to know, for the places in its forms.

    ``forms`` come with whether they are needed. The others can be left out.
    ``given`` says more about the arguments: a description each, or a JSON Schema. A
    schema may have a ``default``, and the ``format`` ``path``, which also understands
    places such as ``documents:letters``.
    """

    def __init__(
        self, forms: Iterable[tuple[Form, bool]], given: Mapping[str, Any] | None = None
    ) -> None:
        kinds: dict[str, dict[str, Any]] = {}
        required: dict[str, None] = {}
        for form, is_needed in forms:
            for place in form.places:
                usual = "string" if place.text is None else "boolean"
                kinds.setdefault(place.name, {"type": usual})
                if is_needed and place.text is None:
                    required[place.name] = None
        self._defaults: dict[str, Any] = {}
        self._paths: list[str] = []
        for name, about in (given or {}).items():
            if name not in kinds:
                places = ", ".join(f"{{{each}}}" for each in kinds) or "none"
                raise ConfigError(f"there is no place for the argument {name}. Places: {places}")
            self._describe(name, about, kinds, required)
        self.schema: dict[str, Any] = {"type": "object", "properties": kinds}
        if required:
            self.schema["required"] = list(required)
        self.schema["additionalProperties"] = False

    def _describe(
        self,
        name: str,
        about: Any,
        kinds: dict[str, dict[str, Any]],
        required: dict[str, None],
    ) -> None:
        if isinstance(about, str):
            kinds[name]["description"] = about
            return
        if not isinstance(about, dict):
            raise ConfigError(f"the argument {name} needs a description or a JSON Schema")
        schema = {**({} if {"enum", "anyOf", "oneOf"} & about.keys() else kinds[name]), **about}
        if schema.get("format") == "path":
            del schema["format"]
            self._paths.append(name)
        is_required = schema.pop("required", None)  # people write it here
        if "default" in schema:
            self._defaults[name] = schema["default"]
            required.pop(name, None)
        if isinstance(is_required, bool):
            if is_required:
                required[name] = None
            else:
                required.pop(name, None)
        kinds[name] = schema

    def complete(self, values: dict[str, Any]) -> dict[str, Any]:
        """The values with the defaults, and with places turned into paths."""
        found = {**self._defaults, **{k: v for k, v in values.items() if v is not None}}
        for name in self._paths:
            if isinstance(found.get(name), str):
                from ..device.paths import expand_path

                found[name] = expand_path(found[name])
        return found
