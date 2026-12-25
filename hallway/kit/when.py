"""Understands when something shall happen, however it is written.

A length of time can be ``30m``, ``1 hour and 30 minutes`` or ``half an hour``, and a
time of day ``07:30``, ``7.30 pm`` or ``noon``. People and models write all of that,
and a small model gets a text like this right far more often than numbers of hours,
minutes and seconds.
"""

from __future__ import annotations

import re

_SAYINGS = (
    (re.compile(r"\ban? hour and a half\b|\b(?:an?|one) and a half hours?\b"), "90 min"),
    (re.compile(r"\bhalf (?:an? )?hour\b"), "30 min"),
    (re.compile(r"\b(?:a )?quarter (?:of )?(?:an? )?hour\b"), "15 min"),
    (re.compile(r"\b(\d+) and a half\b"), r"\1.5"),
    (re.compile(r"\b(?:an?|one)\b"), "1"),
)
_UNITS = (
    (86400.0, re.compile(r"d|days?|tage?")),
    (3600.0, re.compile(r"h|hrs?|hours?|std|stunden?|horas?|heures?|or[ae]")),
    (60.0, re.compile(r"m|min[a-z]*")),
    (1.0, re.compile(r"s|se[ckg][a-z]*")),
)
_PART = re.compile(r"(\d+(?:[.,]\d+)?)\s*([a-z]+)\.?")
#: What may stand between two parts, or before the first one.
_BETWEEN = re.compile(r"[\s,&]*(?:\b(?:and|und|et|y|e)\b)?\s*")
_BEFORE = re.compile(r"(?:in|after|for)\s+")
_CLOCK = re.compile(r"(\d{1,2}):(\d{2}):(\d{2})")

_TIME = re.compile(
    r"(\d{1,2})(?:\s*[:.]\s*(\d{2})(?::\d{2})?)?\s*(am|pm|a\.m\.|p\.m\.|uhr|o'clock|h)?"
)
_NAMES = {"noon": (12, 0), "midday": (12, 0), "midnight": (0, 0)}


def length_of(text: str) -> float | None:
    """How many seconds a length of time has. None if the text is none."""
    text = _BEFORE.sub("", text.strip().lower(), count=1)
    found = _CLOCK.fullmatch(text)
    if found is not None:
        return int(found[1]) * 3600.0 + int(found[2]) * 60 + int(found[3])
    for pattern, meaning in _SAYINGS:
        text = pattern.sub(meaning, text)
    seconds, position = 0.0, 0
    for part in _PART.finditer(text):
        between = text[position : part.start()]
        size = next((size for size, unit in _UNITS if unit.fullmatch(part[2])), None)
        if size is None or (between and not _BETWEEN.fullmatch(between)):
            return None
        seconds += float(part[1].replace(",", ".")) * size
        position = part.end()
    return seconds if position and not text[position:].strip() else None


def time_of_day(text: str) -> tuple[int, int] | None:
    """The hour and the minute, or None if the text is no time of day.

    ``7h30`` is none, because it may as well be a length.
    """
    text = text.strip().lower()
    if text in _NAMES:
        return _NAMES[text]
    found = _TIME.fullmatch(text)
    if found is None:
        return None
    hour, minute = int(found[1]), int(found[2] or 0)
    half = found[3] if found[3] and found[3][0] in "ap" else ""
    if minute > 59 or not (1 <= hour <= 12 if half else hour <= 23):
        return None
    if half:
        hour = hour % 12 + (12 if half[0] == "p" else 0)
    return hour, minute
