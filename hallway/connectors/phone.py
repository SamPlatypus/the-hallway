"""What the phone can do, as tools: ``hallway plug phone``.

What a model may *know* about the phone is another matter, see ``hallway share
phone``. Both use the app Termux:API.

What reaches other people, costs money or is private is only offered if it was
asked for by name, with ``also``. Such a tool asks the user every single time,
because a model can misunderstand something, and a text that it has read may try to
talk it into something.
"""

from __future__ import annotations

import datetime
import os
import re
import time
from typing import Annotated, Any, Literal

from ..device import apps, facts, termux, voice
from ..errors import ConfigError, NotFound, ToolError
from ..kit.context import Context
from ..kit.hints import Field
from ..kit.inline import request_of
from ..kit.when import length_of, moment_of
from ..protocol.versions import META_ASKS
from ..tools.tool import tool
from .base import Connector

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable

#: Does something that does not last, and only on this phone.
_HARMLESS: dict[str, Any] = {"destructive": False, "open_world": False}
#: Asks the user itself, so nobody else has to.
_ASKS: dict[str, Any] = {"destructive": False, "open_world": True, "meta": {META_ASKS: True}}
#: An error, because small models overlook this in a result, and say that it is done.
_NO = "The user has not agreed. Nothing was done."

#: Examples of times. Without one for tomorrow, a small model wrote a date, and a wrong one.
_WHEN = "in 20 minutes, or: at 07:30, or: tomorrow at 18:00, or: on January 12 at 10:30"
#: Whoever says "tomorrow" before this hour has not slept yet, and means today.
_MORNING = 5
_NUMBER = re.compile(r"\+?[0-9*#]{2,20}")
_LANGUAGE = re.compile(r"([a-z]{2,3})(?:[-_]([a-z]{2}))?", re.IGNORECASE)
_SCHEME = re.compile(r"[a-z][a-z0-9+.-]*:", re.IGNORECASE)
#: Addresses that lead into the phone instead of to an app.
_CLOSED = ("file:", "content:", "intent:", "android-app:", "javascript:", "data:")
#: An address with a space where the name of a computer is.
_NO_HOST = re.compile(r"[a-z][a-z0-9+.-]*://[^/?#]*\s", re.IGNORECASE)
#: What looks like the name of a file, such as ``notes/shopping list.md``.
_FILE_NAME = re.compile(r"[^\s/:][^\n:]{0,200}\.\w{1,8}")
#: Texts can be longer, but then nobody listens any more.
_MAX_SPOKEN = 5_000
#: Android refuses to pass on much more than this.
_MAX_COPIED = 100_000
_DAY = 24 * 3600
#: Taking a photo: the camera has to start, to focus and to save.
_PHOTO_SECONDS = 30.0
#: A change of the charge by less than this is not worth an event.
_BATTERY_STEP = 5


class Phone(Connector):
    """The phone itself: notifications, flashlight, timer, speech and more."""

    limits_itself = True
    timeout = None
    optional = ("vibrate", "volume", "brightness", "photo", "sms", "call")

    language: Annotated[str, Field("The language in which it speaks, such as en or de-AT")] = ""
    photos: Annotated[str, Field("Where new photos go")] = "pictures:Hallway"
    events: Annotated[
        list[Literal["battery", "charging", "wifi", "notifications"]],
        Field("What shall become an event, such as phone.battery"),
    ] = []
    every: Annotated[float, Field("Seconds between two looks for events", minimum=5)] = 60

    def __init__(self, **settings: Any) -> None:
        super().__init__(**settings)
        self.watches = bool(self.events)
        self.sends = tuple(each.replace("notifications", "notification") for each in self.events)
        self._language: tuple[str, ...] = ()
        if self.language:
            found = _LANGUAGE.fullmatch(self.language)
            if found is None:
                raise ConfigError(f"language has to be like en or de-AT, not {self.language}")
            self._language = ("-l", found[1].lower())
            if found[2]:
                self._language += ("-n", found[2].upper())

    def open(self) -> None:
        """Say at once what is missing."""
        if termux.program("termux-toast") is None:
            if termux.program("termux-setup-storage") is None:
                raise ToolError("this is not a phone with Termux")
            raise ToolError(
                "the package termux-api is missing. Run: pkg install termux-api. The app "
                "Termux:API is needed as well, from the same source as Termux"
            )
        termux.forget_silence()

    # -- what everybody may use --------------------------------------------

    @tool(**_HARMLESS)
    def notify(
        self,
        text: Annotated[str, Field("What it says")],
        title: Annotated[str, Field("A short title")] = "",
    ) -> str:
        """Shows a notification on the phone."""
        name = f"{self.name}-{os.urandom(4).hex()}"
        arguments = ["--id", name, "--title", _argument(title or "Hallway"), "--content", text]
        termux.do("termux-notification", *arguments, seconds=10)
        return "The phone shows it."

    @tool(**_HARMLESS)
    def speak(
        self,
        ctx: Context,
        text: Annotated[str, Field("What to say, or the name of a shared file to read it aloud")],
    ) -> str:
        """Says something aloud."""
        file = self._file_in(text)
        if file:
            text = _read(file, text, _MAX_SPOKEN)
        words = voice.speakable(text)[:_MAX_SPOKEN]
        if not words:
            raise ToolError("There is nothing to say.")
        cancel = request_of(ctx).cancel
        seconds = 30 + len(words) / 6
        termux.do("termux-tts-speak", *self._language, text=words, seconds=seconds, cancel=cancel)
        return "The phone has read it aloud." if file else "The phone has said it."

    @tool(**_HARMLESS)
    def flashlight(self, on: Annotated[bool, Field("true for on, false for off")]) -> str:
        """Turns the flashlight on or off."""
        termux.do("termux-torch", "on" if on else "off")
        return f"The flashlight is {'on' if on else 'off'} now."

    # One tool for both, with a text. Given two, small models took the alarm clock for
    # "remind me in 20 minutes", and invented a time. Given numbers, they mixed up the units.
    @tool(**_HARMLESS)
    def remind(
        self,
        ctx: Context,
        when: Annotated[str, Field(f"Such as: {_WHEN}")],
        label: Annotated[str, Field("What it is for")] = "",
    ) -> str:
        """Timer, alarm clock and reminders, also for another day."""
        label = _argument(label, "")
        cancel = request_of(ctx).cancel
        about = f": {label}" if label else ""
        length = length_of(when)
        if length is not None and length <= _DAY:
            seconds = round(length)
            if seconds < 1:
                raise ToolError("A timer needs at least a second.")
            apps.set_timer(seconds, label, cancel)
            return f"The timer rings in {_length(seconds)}{about}."
        now = datetime.datetime.now()
        begin, has_time = _begin_of(when, now)
        if has_time and (begin - now).total_seconds() <= _DAY:
            apps.set_alarm(begin.hour, begin.minute, label, cancel)
            day = "today" if begin.date() == now.date() else "tomorrow"
            return f"The alarm rings {day} at {begin:%H:%M}{about}."
        # The alarm clock knows only the next 24 hours.
        apps.new_entry(label, begin, all_day=not has_time, cancel=cancel)
        day = f"{begin:%A, %B} {begin.day}, {begin.year}"
        at = f" at {begin:%H:%M}" if has_time else ""
        return f"The calendar shows a new entry for {day}{at}{about}. Tell the user to save it."

    @tool(**_HARMLESS)
    def copy(
        self, text: Annotated[str, Field("The text, or the name of a shared file to copy its text")]
    ) -> str:
        """Copies a text, so that the user can paste it into any app."""
        file = self._file_in(text)
        termux.do("termux-clipboard-set", text=_read(file, text, _MAX_COPIED) if file else text)
        return "The text of the file is in the clipboard." if file else "It is in the clipboard."

    @tool(name="open", destructive=False, open_world=True)
    def open_it(
        self,
        ctx: Context,
        what: Annotated[
            str, Field("Such as https://example.com, geo:0,0?q=Rome or the name of a shared file")
        ],
    ) -> str:
        """Opens a web page, a place on the map or a file in its app."""
        what = what.strip()
        cancel = request_of(ctx).cancel
        if what.lower().startswith("www."):
            what = f"https://{what}"
        if _SCHEME.match(what) and not self._means_file(what):
            is_odd = not what.isprintable() or _NO_HOST.match(what)
            if is_odd or what.lower().startswith(_CLOSED):
                raise ToolError(f"{what} cannot be opened.")
            # Models write the name of a place as people do.
            apps.open_url(what.replace(" ", "%20"), cancel)
            return f"The phone opens {what}"
        from ..device.paths import shorten

        path = self.shared_file(what)
        apps.open_file(path, cancel)
        return f"The phone opens {shorten(path)}"

    @tool(**_HARMLESS)
    def share(
        self,
        ctx: Context,
        text: Annotated[str, Field("A text to share")] = "",
        file: Annotated[str, Field("Or the name of a shared file")] = "",
    ) -> str:
        """Shows the apps that can take a text or a file. The user picks one and sends it."""
        if bool(text) == bool(file):
            raise ToolError("Give either a text or a file.")
        path = self.shared_file(file) if file else self._file_in(text)
        arguments = ["-a", "send"]
        if path:
            arguments.append(path)
            text = ""
        cancel = request_of(ctx).cancel
        termux.do("termux-share", *arguments, text=text or None, seconds=20, cancel=cancel)
        return "The phone shows where it can go. The user decides."

    # -- what has to be asked for ------------------------------------------

    @tool(**_HARMLESS)
    def vibrate(self, seconds: Annotated[float, Field(minimum=0.05, maximum=10)] = 1) -> str:
        """Lets the phone vibrate, even if it is in silent mode."""
        termux.do("termux-vibrate", "-f", "-d", str(round(seconds * 1000)))
        return "It vibrates."

    @tool(**_HARMLESS)
    def volume(
        self,
        percent: Annotated[float, Field(minimum=0, maximum=100)],
        of: Annotated[
            Literal["music", "ring", "alarm", "notification", "call", "system"],
            Field("Which volume"),
        ] = "music",
    ) -> str:
        """Sets how loud something is."""
        known = termux.ask("termux-volume")
        found = [each for each in known or () if each.get("stream") == of]
        if not found:
            raise ToolError(f"This phone has no volume for {of}.")
        level = round(int(found[0]["max_volume"]) * percent / 100)
        termux.do("termux-volume", of, str(level))
        return f"The volume of {of} is at {percent:g} % now."

    @tool(**_HARMLESS)
    def brightness(
        self, percent: Annotated[float | None, Field("Empty lets the phone decide")] = None
    ) -> str:
        """Sets how bright the screen is."""
        if percent is None:
            termux.do("termux-brightness", "auto")
            return "The phone sets the brightness itself now."
        if not 0 <= percent <= 100:
            raise ToolError("percent has to be between 0 and 100.")
        termux.do("termux-brightness", str(round(255 * percent / 100)))
        return f"The brightness is at {percent:g} % now."

    @tool(**_ASKS)
    def photo(self, ctx: Context, camera: Literal["back", "front"] = "back") -> str:
        """Takes a photo and saves it. The user has to agree."""
        if not ctx.confirm(f"Take a photo with the {camera} camera?"):
            raise ToolError(_NO)
        from ..device.paths import shorten

        cancel = request_of(ctx).cancel
        cameras = termux.ask("termux-camera-info", cancel=cancel) or ()
        numbers = [str(each.get("id")) for each in cameras if each.get("facing") == camera]
        if not numbers:
            raise ToolError(f"This phone has no {camera} camera.")
        path = ""
        try:
            path = _new_file(self.photos, time.strftime("%Y-%m-%d %H.%M.%S"), ".jpg")
            termux.do(
                "termux-camera-photo", "-c", numbers[0], path, seconds=_PHOTO_SECONDS, cancel=cancel
            )
            if not os.path.getsize(path):
                raise ToolError("The camera has not taken a photo. Does another app use it?")
        except BaseException as exc:
            _remove_empty(path)
            if isinstance(exc, OSError):
                raise ToolError(f"The photo cannot be saved: {exc.strerror}") from None
            raise
        try:
            termux.call("termux-media-scan", path)  # so that other apps see it
        except ToolError as exc:
            self.log.debug("%s", exc)
        return f"The photo is saved as {shorten(path)}"

    @tool(**_ASKS)
    def sms(self, ctx: Context, number: str, text: str) -> str:
        """Sends a text message (SMS). The user has to agree."""
        number = _phone_number(number)
        if not ctx.confirm(f"Send this text message to {number}?\n\n{text}"):
            raise ToolError(_NO)
        cancel = request_of(ctx).cancel
        termux.do("termux-sms-send", "-n", number, text=text, seconds=20, cancel=cancel)
        return f"The message to {number} is on its way."

    @tool(**_ASKS)
    def call(self, ctx: Context, number: str) -> str:
        """Calls a telephone number. The user has to agree."""
        number = _phone_number(number)
        if not ctx.confirm(f"Call {number}?"):
            raise ToolError(_NO)
        termux.do("termux-telephony-call", number, seconds=20)
        return f"The phone calls {number}."

    def _file_in(self, text: str) -> str:
        """The path of a shared file if the text is only its name, otherwise nothing.

        A small model that shall copy a file or read it aloud often gives its name.
        That is even better: it need not read the file and write all of it again,
        which takes long and leads to mistakes.
        """
        if _FILE_NAME.fullmatch(text.strip()):
            try:
                path = self.shared_file(text.strip(), exact=True)
            except NotFound:
                return ""
            if os.path.isfile(path):
                return path
        return ""

    def _means_file(self, text: str) -> bool:
        from ..device.paths import is_from_app, is_place

        return is_place(text) or is_from_app(text)

    # -- events ------------------------------------------------------------

    def watch(self) -> None:
        """Look again and again, because Android does not tell a program like this."""
        looks = [_LOOKS[name](self) for name in dict.fromkeys(self.events)]
        for look in looks:
            look.first()
        while not self.wait(self.every):
            for look in looks:
                look.again()


class _Look:
    """Remembers how something was, and sends an event if it is different now."""

    def __init__(self, phone: Phone) -> None:
        self.phone = phone
        self.known: Any = None

    def read(self) -> Any:
        """How it is now. None if that cannot be found out."""
        raise NotImplementedError

    def compare(self, now: Any) -> Any:
        """Send events, and return what to remember."""
        raise NotImplementedError

    def first(self) -> None:
        self.known = self.read()

    def again(self) -> None:
        now = self.read()
        if now is not None:
            self.known = now if self.known is None else self.compare(now)

    def battery(self) -> dict[str, Any] | None:
        found = facts.battery(max_age=self.phone.every / 2)
        if "percent" not in found:
            return None
        return {"percent": found["percent"], "charging": bool(found.get("charging"))}


class _Battery(_Look):
    def read(self) -> Any:
        return self.battery()

    def compare(self, now: Any) -> Any:
        if abs(now["percent"] - self.known["percent"]) < _BATTERY_STEP:
            return self.known
        self.phone.emit("battery", **now)
        return now


class _Charging(_Look):
    def read(self) -> Any:
        return self.battery()

    def compare(self, now: Any) -> Any:
        if now["charging"] != self.known["charging"]:
            self.phone.emit("charging", on=now["charging"], percent=now["percent"])
        return now


class _Wifi(_Look):
    def read(self) -> Any:
        try:
            found = termux.ask("termux-wifi-connectioninfo")
        except ToolError as exc:
            if "No current connection" in str(exc):
                return {"connected": False, "name": ""}
            raise
        name = str(found.get("ssid") or "").strip('"')
        is_there = found.get("ip") not in (None, "", "0.0.0.0")
        # Android keeps the name to itself unless Termux:API may know the location.
        known = is_there and not name.startswith("<unknown")
        return {"connected": is_there, "name": name if known else ""}

    def compare(self, now: Any) -> Any:
        if now != self.known:
            self.phone.emit("wifi", **now)
        return now


class _Notifications(_Look):
    def read(self) -> Any:
        found = termux.ask("termux-notification-list", seconds=10)
        return {
            (each.get("key"), each.get("title"), each.get("content")): {
                "app": str(each.get("packageName") or ""),
                "title": str(each.get("title") or ""),
                "text": str(each.get("content") or ""),
            }
            for each in found or ()
            # Those of Hallway itself come from Termux:API. They would never end.
            if not str(each.get("packageName") or "").startswith("com.termux")
        }

    def compare(self, now: Any) -> Any:
        for key, notification in now.items():
            if key not in self.known:
                self.phone.emit("notification", **notification)
        return now


_LOOKS: dict[str, Callable[[Phone], _Look]] = {
    "battery": _Battery,
    "charging": _Charging,
    "wifi": _Wifi,
    "notifications": _Notifications,
}


def _argument(text: str, otherwise: str = "Hallway") -> str:
    """The app takes a backslash at the end for one that belongs to the quotation mark."""
    return " ".join(text.split()).rstrip("\\ ") or otherwise


def _read(path: str, name: str, limit: int) -> str:
    """The text of a file, unless that is more than ``limit`` bytes."""
    from ..resources.files import explain, read_lines

    try:
        with open(path, "rb") as file:
            part = read_lines(file, name, 1, None, limit)
    except OSError as exc:
        raise explain(exc, name) from None
    if part.is_cut or part.following is not None:
        raise ToolError(f"{name} is too long for this. Read it, and then use a part of it.")
    return part.text


def _new_file(folder: str, name: str, ending: str) -> str:
    """Make an empty file that nobody else has. Returns its path."""
    from itertools import count

    from ..device.paths import expand_path

    folder = expand_path(folder)
    os.makedirs(folder, exist_ok=True)
    for number in count(1):
        path = os.path.join(folder, f"{name}{f' ({number})' if number > 1 else ''}{ending}")
        try:
            os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644))
        except FileExistsError:
            continue
        break
    return path


def _remove_empty(path: str) -> None:
    try:
        if not os.path.getsize(path):
            os.unlink(path)
    except OSError:
        pass


def _begin_of(text: str, now: datetime.datetime) -> tuple[datetime.datetime, bool]:
    """When something shall happen, and whether the time of day matters."""
    length = length_of(text)
    if length is not None and length % _DAY:
        return now + datetime.timedelta(seconds=length), True
    day, at = moment_of(text, now)
    today = now.date()
    if day not in (None, today) and at == (0, 0) and "00:00" in text:
        at = None  # a model that knows of no time writes that
    if at is None and day in (None, today):
        raise ToolError(f"{text} is not clear. Write it like: {_WHEN}.")
    is_later = at is not None and at > (now.hour, now.minute)
    means_today = now.hour < _MORNING and text.lower().split().count("tomorrow") > 0
    if day is None or (is_later and means_today and (day - today).days == 1):
        day = today if is_later else today + datetime.timedelta(1)
    begin = datetime.datetime.combine(day, datetime.time(*(at or ())))
    if day == today and begin <= now:
        raise ToolError(f"It is {now:%H:%M} already.")
    if day < today:
        raise ToolError(f"{begin:%Y-%m-%d} is over. Today is {today}.")
    return begin, at is not None


def _length(seconds: int) -> str:
    parts = []
    for name, size in (("hour", 3600), ("minute", 60), ("second", 1)):
        count, seconds = divmod(seconds, size)
        if count:
            parts.append(f"{count} {name}{'' if count == 1 else 's'}")
    return " and ".join(parts)


def _phone_number(text: str) -> str:
    """Only signs that belong to one, so that nothing else can get into the program."""
    number = re.sub(r"[\s()/.\-]", "", text)
    if not _NUMBER.fullmatch(number):
        raise ToolError(f"{text} is not a telephone number.")
    return number
