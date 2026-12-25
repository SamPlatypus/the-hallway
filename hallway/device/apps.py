"""Starting other apps of the phone, with the program ``am`` of Termux.

Apps tell each other what to do with *intents*: an action, such as "set a timer",
with some details. Every clock app knows the ones for timers and alarms.
"""

from __future__ import annotations

import datetime
import os

from ..errors import ToolError
from . import termux

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Mapping

    from ..server.cancel import CancelToken

VIEW = "android.intent.action.VIEW"
SET_TIMER = "android.intent.action.SET_TIMER"
SET_ALARM = "android.intent.action.SET_ALARM"
INSERT = "android.intent.action.INSERT"
#: The entries of the calendar, and what one of them is.
_ENTRIES = "content://com.android.calendar/events"
_ENTRY = "vnd.android.cursor.dir/event"
#: Larger numbers need another option of ``am``.
_MAX_INT = 2**31 - 1
_ALARM = "android.intent.extra.alarm"
#: Starting ``am`` takes a second or two, because it needs a Java machine.
SECONDS = 20.0
#: Without this, Android refuses quietly while Termux is in the background.
_CHECK = "--check-draw-over-apps-permission"


def start(
    action: str,
    *,
    data: str = "",
    kind: str = "",
    extras: Mapping[str, str | int | bool] | None = None,
    cancel: CancelToken | None = None,
) -> None:
    """Have another app do something. Raises :class:`ToolError` if there is none.

    ``data`` is the address of what it is about, and ``kind`` its MIME type.
    """
    command = ["--user", os.environ.get("TERMUX__USER_ID") or "0", "-a", action]
    if data:
        command += ["-d", data]
    if kind:
        command += ["-t", kind]
    for name, value in (extras or {}).items():
        if isinstance(value, bool):
            command += ["--ez", name, "true" if value else "false"]
        elif isinstance(value, int):
            command += ["--ei" if value <= _MAX_INT else "--el", name, str(value)]
        else:
            command += ["--es", name, value]
    if termux.program("am") is None:
        raise ToolError("This is only possible on a phone with Termux.")
    try:
        output = termux.call("am", "start", _CHECK, *command, seconds=SECONDS, cancel=cancel)
    except ToolError as exc:
        if "unknown option" not in str(exc).lower():
            raise ToolError(_explain(str(exc))) from None
        output = termux.call("am", "start", *command, seconds=SECONDS, cancel=cancel)
    if "Error:" in output:
        raise ToolError(_explain(output))


def _explain(problem: str) -> str:
    if "over other apps" in problem or "pop-up windows" in problem:
        return (
            "Android does not let Termux open other apps while it is in the background. Allow it "
            "in the settings of the phone: Apps, Termux, Display over other apps."
        )
    if "unable to resolve" in problem:
        return "There is no app on this phone that can do this."
    if "ermission" in problem:
        return f"Android does not allow this: {_last(problem)}"
    return _last(problem)


def _last(problem: str) -> str:
    """The line that says what is wrong, without what comes before it."""
    lines = [line.strip() for line in problem.splitlines() if line.strip()]
    wrong = [line for line in lines if "Error:" in line] or lines
    return wrong[-1].partition("Error:")[2].strip()[:300] or wrong[-1][:300]


def open_url(url: str, cancel: CancelToken | None = None) -> None:
    """Open an address in the app that belongs to it, such as the browser."""
    start(VIEW, data=url, cancel=cancel)


def open_file(path: str, cancel: CancelToken | None = None) -> None:
    termux.do("termux-open", path, seconds=SECONDS, cancel=cancel)


def set_timer(seconds: int, label: str = "", cancel: CancelToken | None = None) -> None:
    extras: dict[str, str | int | bool] = {
        f"{_ALARM}.LENGTH": seconds,
        f"{_ALARM}.SKIP_UI": True,
    }
    if label:
        extras[f"{_ALARM}.MESSAGE"] = label
    start(SET_TIMER, extras=extras, cancel=cancel)


def set_alarm(hour: int, minute: int, label: str = "", cancel: CancelToken | None = None) -> None:
    extras: dict[str, str | int | bool] = {
        f"{_ALARM}.HOUR": hour,
        f"{_ALARM}.MINUTES": minute,
        f"{_ALARM}.SKIP_UI": True,
    }
    if label:
        extras[f"{_ALARM}.MESSAGE"] = label
    start(SET_ALARM, extras=extras, cancel=cancel)


def new_entry(
    title: str, begin: datetime.datetime, *, all_day: bool, cancel: CancelToken | None = None
) -> None:
    """Show a new entry for the calendar. It is only there once the user has saved it."""
    if all_day:  # such a day has no time zone, and the calendar expects this one
        begin = datetime.datetime.combine(begin, datetime.time(), datetime.timezone.utc)
    extras: dict[str, str | int | bool] = {"beginTime": round(begin.timestamp() * 1000)}
    if all_day:
        extras["allDay"] = True
    if title:
        extras["title"] = title
    start(INSERT, data=_ENTRIES, kind=_ENTRY, extras=extras, cancel=cancel)
