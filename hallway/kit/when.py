"""Understands when something shall happen, however it is written.

A length of time can be ``30m``, ``1 hour and 30 minutes`` or ``half an hour``, a time
of day ``07:30``, ``7.30 pm`` or ``noon``, and a day ``tomorrow``, ``on Tuesday`` or
``January 12``. People and models write all of that, and a small model gets a text like
this right far more often than numbers of hours, minutes and seconds.
"""

from __future__ import annotations

import datetime
import re

_SAYINGS = (
    (re.compile(r"\ban? hour and a half\b|\b(?:an?|one) and a half hours?\b"), "90 min"),
    (re.compile(r"\bhalf (?:an? )?hour\b"), "30 min"),
    (re.compile(r"\b(?:a )?quarter (?:of )?(?:an? )?hour\b"), "15 min"),
    (re.compile(r"\b(\d+) and a half\b"), r"\1.5"),
    (re.compile(r"\b(?:an?|one)\b"), "1"),
)
_DAY = 86400.0
_UNITS = (
    (7 * _DAY, re.compile(r"weeks?|wochen?")),
    (_DAY, re.compile(r"d|days?|tage?")),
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
_DAYS = {"today": 0, "tomorrow": 1, "day after tomorrow": 2}
_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_MONTHS = (
    *("january", "february", "march", "april", "may", "june"),
    *("july", "august", "september", "october", "november", "december"),
)
#: A time of day next to a day. A single number is only one after "at": the other may be
#: the day of a month.
_AT = re.compile(
    r"\b(?:at\s+)?(\d{1,2}[:.]\d{2}(?::\d{2})?(?:\s*[ap]\.?m\b\.?)?|\d{1,2}\s*(?:[ap]\.?m\b\.?"
    r"|o'clock|uhr)|noon|midday|midnight)(?![\d.:])|\bat\s+(\d{1,2})(?![\d.:-])"
)
#: What stands around a day and does not change it.
_AROUND = re.compile(r"(?<=\d)(?:st|nd|rd|th)\b|\b(?:on|the|of|next|this|coming)\b|,")
_DATE = re.compile(r"(\d{4})-(\d{1,2})-(\d{1,2})")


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


def day_of(text: str, today: datetime.date) -> datetime.date | None:
    """The day that a text means: the next one that fits. None if the text is none.

    Only words in English and ``2027-01-12`` are known, because dates such as 5/6 mean
    something else in every country.
    """
    words = _words(text)
    text = " ".join(words)
    if text in _DAYS:
        return today + datetime.timedelta(_DAYS[text])
    length = length_of(text)
    if length is not None:
        days, rest = divmod(length, _DAY)
        return today + datetime.timedelta(days) if days and not rest else None
    weekday = _place(words[0], _WEEKDAYS) if words else None
    if weekday is not None:
        del words[0]  # whoever says the date as well might be wrong about the weekday
        if not words:
            return today + datetime.timedelta((weekday - today.weekday()) % 7)
    date = _DATE.fullmatch(" ".join(words))
    if date is not None:
        return _date(int(date[1]), int(date[2]), int(date[3]))
    if len(words) not in (2, 3):
        return None
    if words[0].isdigit():
        words[:2] = words[1], words[0]
    month = _place(words[0], _MONTHS)
    if month is None or not all(word.isdecimal() for word in words[1:]):
        return None
    if len(words) == 3:
        return _date(int(words[2]), month + 1, int(words[1]))
    # February 29 is up to eight years away.
    years = range(today.year, today.year + 9)
    found = (_date(year, month + 1, int(words[1])) for year in years)
    return next((day for day in found if day is not None and day >= today), None)


def moment_of(
    text: str, now: datetime.datetime
) -> tuple[datetime.date | None, tuple[int, int] | None]:
    """The day and the time of day in a text such as ``on Tuesday at 10:30``.

    Either of them is None if it is missing, and both if the text is not clear.
    """
    text = re.sub(r"(\d{4}-\d\d-\d\d)t(?=\d)", r"\1 ", text.strip().lower())
    at = time_of_day(text)
    if at is not None:
        return None, at
    found = _AT.search(text)
    if found is not None:
        at = time_of_day(found[1] or found[2])
        text = f"{text[: found.start()]} {text[found.end() :]}"
        if at is None or not text.strip():
            return None, at
    day = day_of(text, now.date())
    if day is None:
        return None, None
    is_over = at is None or at <= (now.hour, now.minute)
    if day == now.date() and is_over and _place(" ".join(_words(text)), _WEEKDAYS) is not None:
        day += datetime.timedelta(7)
    return day, at


def _words(text: str) -> list[str]:
    """What matters for the day in a text."""
    return _AROUND.sub(" ", text.lower()).split()


def _place(word: str, names: tuple[str, ...]) -> int | None:
    """Which of the names this is, also if it is short, such as ``tue`` or ``sept.``."""
    word = word.rstrip(".")
    if len(word) < 3:
        return None
    return next((i for i, name in enumerate(names) if name.startswith(word)), None)


def _date(year: int, month: int, day: int) -> datetime.date | None:
    try:
        return datetime.date(year, month, day)
    except ValueError:
        return None
