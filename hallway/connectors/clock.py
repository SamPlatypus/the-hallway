"""Sends an event at certain times.

::

    "morning": {"use": "clock", "at": "07:00", "days": "mon-fri"}

Then ``morning.due`` happens at seven, and a plugin with ``@on("morning.due")`` can
do something. A phone that sleeps does not wake up for that. It happens as soon as
the phone is awake, unless that is much too late.
"""

from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime, timedelta
from typing import Annotated, Any

from ..device.clock import sleep_until
from ..errors import ConfigError
from ..kit.hints import Field
from ..kit.when import length_of
from .base import Connector

_DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_AT = re.compile(r"([01]?\d|2[0-3]):([0-5]\d)")
_DAY = 24 * 3600
#: The clock of a phone is corrected by a second now and then. That is not meant
#: by setting it back.
_JUMP = 60.0


class Clock(Connector):
    """Sends an event at certain times."""

    sends = ("due",)

    at: Annotated[str | list[str], Field("A time of day such as 07:00, or several")] = []
    every: Annotated[
        str | float, Field("Or again and again, such as 30m or 2h, counted from midnight")
    ] = ""
    days: Annotated[str | list[str], Field("Such as mon-fri or sat,sun. Usually every day")] = ""
    max_late: Annotated[
        str | float, Field("How late it may be if the phone was asleep or the server off")
    ] = "1h"

    def __init__(self, **settings: Any) -> None:
        super().__init__(**settings)
        given = [self.at] if isinstance(self.at, str) else self.at
        self._times = sorted({_time_of_day(each) for text in given for each in text.split(",")})
        self._every = seconds_of(self.every, "every") if self.every else 0.0
        if bool(self._times) == bool(self._every):
            raise ConfigError("either at or every is needed, such as at=07:00 or every=30m")
        if self._every and not 1 <= self._every <= _DAY:
            raise ConfigError("every has to be between a second and a day")
        self._days = _days(self.days if isinstance(self.days, str) else ",".join(self.days))
        self._max_late = seconds_of(self.max_late, "max_late")

    def watch(self) -> None:
        last = self._last()
        while True:
            now = time.time()
            if last > now + _JUMP:
                last = now  # somebody has set the clock back
            planned = self.next(max(last, now - self._max_late))
            sleep_until(planned, self._end)
            now = time.time()
            if self._end.cancelled:
                return
            if now < planned:
                continue
            # After a long sleep, once is enough for what happens every hour.
            last = planned if self._times else max(planned, now)
            self._remember(last)
            if now - planned <= self._max_late:
                when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(planned))
                self.emit("due", planned=when, late=int(now - planned))

    def next(self, after: float) -> float:
        """The first time after this one, both in seconds since 1970."""
        # When the clock is put forward, it never shows some times. What was planned for
        # them happens an hour later. Android's own function, time.mktime, would refuse.
        now = datetime.fromtimestamp(after)
        today = datetime(now.year, now.month, now.day)
        for later in range(9):  # a week, and today may be over already
            midnight = today + timedelta(days=later)
            if midnight.weekday() not in self._days:
                continue
            if self._every:
                begin = midnight.timestamp()
                number = max(int((after - begin) // self._every) + 1, 0)
                found = begin + number * self._every
                if found < (midnight + timedelta(days=1)).timestamp():
                    return found
            for hour, minute in self._times:
                found = midnight.replace(hour=hour, minute=minute).timestamp()
                if found > after:
                    return found
        raise AssertionError("every week has all days")

    def facts(self) -> dict[str, Any]:
        found = time.localtime(self.next(time.time()))
        return {"next": time.strftime("%Y-%m-%d %H:%M", found)}

    # What was done last is remembered. So a server that starts again makes up for
    # what it has missed, and does nothing twice.

    @property
    def _file(self) -> str:
        return os.path.join(self.data_dir, "last.json") if self.data_dir else ""

    def _last(self) -> float:
        try:
            with open(self._file, encoding="utf-8") as file:
                known = json.load(file)
            if known["plan"] == self._plan():
                return float(known["last"])
        except (OSError, ValueError, KeyError, TypeError):
            pass
        now = time.time()
        self._remember(now)
        return now

    def _remember(self, moment: float) -> None:
        if not self._file:
            return
        try:
            with open(f"{self._file}.new", "w", encoding="utf-8") as file:
                json.dump({"plan": self._plan(), "last": moment}, file)
            os.replace(f"{self._file}.new", self._file)
        except OSError as exc:
            self.log.warning("cannot remember when it was due: %s", exc)

    def _plan(self) -> list[Any]:
        """Something else is planned if this changes. Then nothing was missed yet."""
        return [[list(each) for each in self._times], self._every, sorted(self._days)]


def seconds_of(given: str | float, name: str) -> float:
    """``30m``, ``1h 30m``, or a number of seconds."""
    if isinstance(given, str):
        seconds = length_of(given)
        if seconds is not None:
            return seconds
        text = given.strip()
        try:
            given = float(text)
        except ValueError:
            raise ConfigError(f"{name} has to be like 30m, 2h or 1h 30m, not {text}") from None
    if given < 0:
        raise ConfigError(f"{name} cannot be negative")
    return float(given)


def _time_of_day(text: str) -> tuple[int, int]:
    found = _AT.fullmatch(text.strip())
    if found is None:
        raise ConfigError(f"at has to be a time of day like 07:00, not {text.strip()}")
    return int(found[1]), int(found[2])


def _days(text: str) -> frozenset[int]:
    if not text.strip():
        return frozenset(range(7))
    found: set[int] = set()
    for part in text.lower().replace(" to ", "-").split(","):
        names = [end.strip() for end in part.split("-")]
        ends = [n for name in names for n, day in enumerate(_DAYS) if _is_short_for(name, day)]
        if len(names) > 2 or len(ends) != len(names):
            raise ConfigError(f"days has to be like mon-fri or sat,sun, not {text}")
        first, last = ends[0], ends[-1]
        found.update((first + step) % 7 for step in range((last - first) % 7 + 1))
    return frozenset(found)


def _is_short_for(name: str, day: str) -> bool:
    return len(name) >= 3 and day.startswith(name)
