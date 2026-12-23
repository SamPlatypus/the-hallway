"""Comparing texts the way people do, and making them fit."""

from __future__ import annotations

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Sequence


def fold(text: str) -> str:
    """The same for "Müller", "MÜLLER" and "muller"."""
    text = text.casefold()
    if text.isascii():
        return text
    import re
    from unicodedata import normalize

    # Accents become characters of their own, which are then removed.
    return re.sub("[\u0300-\u036f]+", "", normalize("NFKD", text))


def fit(lines: Sequence[str], limit: int, room: int, more: str) -> str:
    """As many lines as there is room for, and what to do about the others.

    A model that gets half of a list has to know that it is only half.
    """
    shown = 0
    for line in lines[:limit]:
        room -= len(line) + 1
        if room < 0 and shown:
            break
        shown += 1
    text = "\n".join(lines[:shown])
    rest = len(lines) - shown
    return f"{text}\n[{rest} {more}]" if rest else text
