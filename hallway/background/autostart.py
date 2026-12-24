"""Starts the server together with the phone, and again after Android has ended it.

Two other apps make that possible: Termux:Boot runs the scripts in a folder when
the phone starts, and Termux:API can run a script from time to time.
"""

from __future__ import annotations

import os
import shlex
import shutil

from ..device import termux
from ..device.paths import is_termux, shorten
from ..errors import HallwayError, ToolError
from ..home import Home
from . import command

#: Identifies the job for Android. Any number, but always the same.
_JOB = "8765"
#: Android does not run jobs more often.
MIN_MINUTES = 15
_SCHEDULER = "termux-job-scheduler"

_ELSEWHERE = """\
this works in Termux. On other systems, a service manager can run the server with:
  {command}
For example systemd, with these lines in ~/.config/systemd/user/hallway.service:
  [Service]
  ExecStart={command}
  ExecReload=kill -HUP $MAINPID
  Restart=on-failure
  [Install]
  WantedBy=default.target"""


def script() -> str:
    """The file that Termux:Boot runs."""
    return os.path.expanduser("~/.termux/boot/hallway")


def is_on() -> bool:
    return os.path.exists(script())


def turn_on(home: Home, *, minutes: int = 0) -> str:
    """Write the script. Returns the path of it.

    With ``minutes``, Android also runs it that often, which starts the server if
    it has been ended.
    """
    if not is_termux():
        foreground = shlex.join(command(home, "--foreground"))
        raise HallwayError(_ELSEWHERE.format(command=foreground))
    if minutes and minutes < MIN_MINUTES:
        raise HallwayError(f"Android allows this every {MIN_MINUTES} minutes at the most")
    path = script()
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    shell = shutil.which("sh") or "/system/bin/sh"
    arguments = command(home)
    arguments[0] = _lasting(arguments[0])
    text = (
        f"#!{shell}\n"
        "# Starts the server of Hallway, unless it is running.\n"
        "# Written by: hallway autostart on\n"
        f"exec {shlex.join(arguments)}\n"
    )
    with open(path, "w", encoding="utf-8") as file:
        file.write(text)
    os.chmod(path, 0o700)
    if minutes:
        _schedule("--script", path, "--period-ms", str(minutes * 60_000), "--persisted", "true")
    return path


def turn_off() -> bool:
    """Undo it. Returns whether there was something to undo."""
    was_on = is_on()
    if was_on:
        os.unlink(script())
    if was_on and termux.program(_SCHEDULER) is not None:
        try:
            _schedule("--cancel")
        except ToolError as exc:
            raise HallwayError(f"{shorten(script())} is deleted, but {exc}") from None
    return was_on


def _schedule(*arguments: str) -> None:
    termux.call(_SCHEDULER, "--job-id", _JOB, *arguments, seconds=15)


def _lasting(python: str) -> str:
    """The name of the interpreter that stays the same when it gets a new version."""
    usual = os.path.join(os.path.dirname(python), "python3")
    try:
        return usual if os.path.samefile(usual, python) else python
    except OSError:
        return python
