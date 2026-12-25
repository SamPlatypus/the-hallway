"""What an event is, and which events a pattern stands for."""

from __future__ import annotations

import json
import re

from ..errors import ToolError

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Iterable
    from typing import Any

MAX_NAME_CHARS = 100
#: An event says that something has happened. Large things belong into a file.
MAX_DATA_BYTES = 64 * 1024

_NAME = re.compile(r"[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*")
_PATTERN = re.compile(r"[A-Za-z0-9_*-]+(?:\.[A-Za-z0-9_*-]+)*")


class Event:
    """Something that has happened: a name such as ``lamp.on``, and facts about it."""

    __slots__ = ("data", "depth", "id", "name", "source", "time")

    def __init__(
        self,
        id: int,
        time: float,
        name: str,
        data: dict[str, Any],
        source: str = "",
        depth: int = 0,
    ) -> None:
        #: Later events have larger numbers.
        self.id = id
        #: When it was, in seconds as ``time.time()`` counts them.
        self.time = time
        self.name = name
        self.data = data
        #: Who has sent it, as far as that is known.
        self.source = source
        #: How many other events have led to this one.
        self.depth = depth

    def pack(self) -> list[Any]:
        """In a form that JSON knows. ``Event(*packed)`` is the event again."""
        return [self.id, self.time, self.name, self.data, self.source, self.depth]

    def to_dict(self) -> dict[str, Any]:
        """What other programs are told."""
        from datetime import datetime

        when = datetime.fromtimestamp(self.time).astimezone().isoformat(timespec="milliseconds")
        found = {"id": self.id, "name": self.name, "data": self.data, "time": when}
        return {**found, "source": self.source} if self.source else found

    def __repr__(self) -> str:
        return f"<Event {self.id} {self.name} {self.data}>"


def check_name(name: Any) -> str:
    """Raise :class:`ToolError` if this cannot be the name of an event."""
    if not isinstance(name, str) or not _NAME.fullmatch(name) or len(name) > MAX_NAME_CHARS:
        raise ToolError(
            f"{name!r} cannot be the name of an event. Use letters, digits, - and _ with dots "
            "between the words, such as lamp.on"
        )
    return name


def check_pattern(pattern: Any) -> str:
    """Raise :class:`ToolError` if this cannot stand for events."""
    if not isinstance(pattern, str) or not _PATTERN.fullmatch(pattern):
        raise ToolError(
            f"{pattern!r} does not stand for any events. Use the name of one, such as lamp.on, or "
            "a * for any letters, such as lamp.*"
        )
    return pattern


def matches(patterns: Iterable[str], name: str) -> bool:
    """Whether one of the patterns stands for this name. A ``*`` is any text."""
    return any(
        pattern in ("*", name)
        or ("*" in pattern and re.fullmatch(pattern.replace(".", r"\.").replace("*", ".*"), name))
        for pattern in patterns
    )


def to_text(data: Any) -> str:
    """The facts as JSON. Raises :class:`ToolError` if they cannot be sent."""
    if not isinstance(data, dict):
        raise ToolError('The data of an event must be an object, such as {"room": "kitchen"}')
    try:
        text = json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError, RecursionError) as exc:
        raise ToolError(f"The data of the event cannot be sent: {exc}") from None
    if len(text) > MAX_DATA_BYTES:
        raise ToolError(
            f"The data of the event is longer than {MAX_DATA_BYTES >> 10} KB. Write it into a file "
            "and send its name."
        )
    return text
