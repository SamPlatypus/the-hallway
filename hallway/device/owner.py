"""The owner of the phone, who answers what an app cannot ask.

A tool may ask the user something while it works: whether to go on, which of two
files, a number that is missing. The question goes to the app that has called the
tool. Many apps cannot show it, llama.cpp among them. But whoever uses such an app
on a phone has this phone in the hand, so a notification reaches the same person.

If somebody else calls a tool from another device, the question goes to the owner
as well. That is who should decide what this phone does.
"""

from __future__ import annotations

from . import apps, question

TYPE_CHECKING = False
if TYPE_CHECKING:
    from typing import Any

    from ..server.cancel import CancelToken

YES, NO = "Yes", "No"
#: How long a notification waits. Most apps wait about a minute or two for a tool.
SECONDS = 60.0
#: After so many answers that do not fit, it gives up.
_TRIES = 3
_DECLINE = {"action": "decline"}
_CANCEL = {"action": "cancel"}


def is_present() -> bool:
    """Whether there is a way to ask."""
    return question.is_possible()


def answer(params: dict[str, Any], who: str, cancel: CancelToken | None = None) -> dict[str, Any]:
    """Answer an ``elicitation/create`` request, as a client does.

    ``who`` wants to know. Raises :class:`~hallway.errors.ToolError` if nothing can
    be shown.
    """
    title = f"{who} asks" if who else "A question"
    message = str(params.get("message") or "")
    if params.get("mode") == "url":
        return _open(str(params.get("url") or ""), title, message, cancel)
    schema = params.get("requestedSchema") or {}
    fields = schema.get("properties") or {}
    if not fields:
        chosen = question.ask(title, message, (YES, NO), seconds=SECONDS, cancel=cancel)
        if chosen is None:
            return _CANCEL
        return {"action": "accept", "content": {}} if chosen == YES else _DECLINE
    content = {}
    for index, (name, field) in enumerate(fields.items()):
        needed = name in (schema.get("required") or ())
        label = _label(name, field, len(fields))
        text = "\n".join(filter(None, [message if index == 0 else "", label]))
        value = _Field(field, needed).ask(title, text, cancel)
        if value is None:
            return _CANCEL
        if value is not _SKIPPED:
            content[name] = value
    return {"action": "accept", "content": content}


def _open(url: str, title: str, message: str, cancel: CancelToken | None) -> dict[str, Any]:
    """Show a page, such as one to log in, if the owner wants to."""
    if not url.startswith(("https://", "http://")):
        return _DECLINE
    text = f"{message}\n{url}".strip()
    chosen = question.ask(title, text, ("Open the page", NO), seconds=SECONDS, cancel=cancel)
    if chosen is None or chosen == NO:
        return _CANCEL if chosen is None else _DECLINE
    apps.open_url(url, cancel)
    return {"action": "accept"}


_SKIPPED = object()


def _label(name: str, field: dict[str, Any], count: int) -> str:
    """What is asked for, if the message does not say it already."""
    text = str(field.get("description") or field.get("title") or "")
    if count > 1:
        title = str(field.get("title") or name.replace("_", " "))
        return title if not text or text == title else f"{title}: {text}"
    return text


class _Field:
    """One value that is asked for."""

    def __init__(self, field: dict[str, Any], needed: bool) -> None:
        self.field = field
        self.needed = needed and "default" not in field
        self.is_list = field.get("type") == "array"
        self.choices = _choices(field.get("items") or {} if self.is_list else field)

    def ask(self, title: str, text: str, cancel: CancelToken | None) -> Any:
        """The value, None if there is no answer, ``_SKIPPED`` if it is not needed."""
        names = list(self.choices)
        room = question.MAX_CHOICES - (0 if self.needed else 1)
        if names and not self.is_list and len(names) <= room:
            shown = names if self.needed else [*names, "Skip"]
            chosen = question.ask(title, text, shown, seconds=SECONDS, cancel=cancel)
            if chosen is None:
                return None
            return self.choices.get(chosen, _SKIPPED)
        if names:
            text += "\n" + "\n".join(f"{n}. {name}" for n, name in enumerate(names, 1))
            if self.is_list:
                text += "\n(Several are possible, with commas between them.)"
        problem = ""
        for _ in range(_TRIES):
            typed = question.ask_text(
                title,
                f"{problem}\n{text}" if problem else text,
                skip="" if self.needed else "Skip",
                seconds=SECONDS,
                cancel=cancel,
            )
            if typed is None:
                return None
            if not typed and not self.needed:
                return _SKIPPED
            value, problem = self._read(typed)
            if not problem:
                return value
        return None

    def _read(self, typed: str) -> tuple[Any, str]:
        """What was meant, and what is wrong with it."""
        from ..registry.schema import Schema
        from ..tools.repair import repair

        value: Any = typed
        if self.is_list:
            parts = [part.strip() for part in typed.split(",")]
            value = [self._choice(part) if self.choices else part for part in parts if part]
        elif self.choices:
            value = self._choice(typed)
        wrapped = {"type": "object", "properties": {"value": self.field}, "required": ["value"]}
        checker = Schema(wrapped)
        given = {"value": value}
        if checker.problems(given):
            given = repair(given, wrapped)
        problems = checker.problems(given)
        if problems:
            text = str(problems[0]).partition(": ")[2] or str(problems[0])
            return None, f"That does not fit: {text}"
        return given["value"], ""

    def _choice(self, typed: str) -> Any:
        """The value for a name or its number."""
        wanted = typed.strip().rstrip(".").lower()
        for number, (name, value) in enumerate(self.choices.items(), 1):
            if wanted in (name.lower(), str(value).lower()):
                return value
            if wanted == str(number) and str(number) not in self.choices:
                return value
        return typed


def _choices(field: dict[str, Any]) -> dict[str, Any]:
    """The possible values, by what to call them. Empty if there are too many to list."""
    if field.get("type") == "boolean":
        return {YES: True, NO: False}
    found = field.get("oneOf") or field.get("anyOf")
    if found:
        return {str(each.get("title") or each.get("const")): each.get("const") for each in found}
    values = field.get("enum") or ()
    names = field.get("enumNames") or values
    return {str(name): value for name, value in zip(names, values, strict=False)}
