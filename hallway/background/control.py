"""Starts, stops and asks the server in the background, from another process."""

from __future__ import annotations

import json
import os
import select
import signal
import subprocess
import time

from ..config import own_environment
from ..connectors import VIA_VARIABLE
from ..device import termux
from ..errors import HallwayError
from ..home import Home
from . import READY_VARIABLE, REFRESH, RESTART, STATUS, command
from .lock import holder
from .logfile import last_lines, open_log

TYPE_CHECKING = False
if TYPE_CHECKING:
    from typing import Any

    from ..client import Client

#: How long a server may take to start, on a slow phone with many plugins.
START_SECONDS = 60.0
#: How long it may take to stop. It finishes running calls first.
STOP_SECONDS = 15.0
#: How long to try again if there is no connection. It may be starting again.
PATIENCE_SECONDS = 5.0
_PAUSE = 0.05


def start(home: str | None = None, *, level: str | None = None) -> bool:
    """Start the server, unless it is running. Returns whether that was necessary.

    ``level`` is how much it writes into its log file. Raises
    :class:`HallwayError` with an explanation if it does not work.
    """
    place = Home(home)
    place.create()
    if holder(place.lock) is not None:
        return False
    reader, writer = os.pipe()
    output = open_log(place.log)
    before = os.fstat(output).st_size
    environment = {**termux.like_a_session(own_environment()), READY_VARIABLE: str(writer)}
    # It outlives the server that may have started this process, and serves others.
    environment.pop(VIA_VARIABLE, None)
    try:
        process = subprocess.Popen(
            command(place, "--foreground", *(["--log", level] if level else [])),
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=output,
            cwd=place.path,
            env=environment,
            pass_fds=(writer,),
            start_new_session=True,  # so it outlives the terminal
        )
    except OSError as exc:
        os.close(reader)
        raise HallwayError(f"cannot start another process: {exc}") from exc
    finally:
        os.close(writer)
        os.close(output)
    answer = _read(reader, START_SECONDS)
    if answer and "pid" in answer:
        process.returncode = 0  # it is meant to go on without this process
        return True
    if holder(place.lock) not in (None, process.pid):
        process.wait()
        return False  # somebody else was faster
    if answer is None:
        process.kill()
        answer = {"error": f"it was not ready after {START_SECONDS:.0f} seconds"}
    try:
        process.wait(STOP_SECONDS)  # it has closed its files, so it is about to end
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()
    lines = last_lines(place.log, 8, after=before)
    why = answer.get("error") or "\n".join(lines) or f"it ended with {process.returncode}"
    raise HallwayError(f"the server did not start: {why}")


def _read(fd: int, seconds: float) -> dict[str, Any] | None:
    """What the server reports. Empty if it ended without a word, None if it takes too long."""
    deadline = time.monotonic() + seconds
    data = b""
    with open(fd, "rb", buffering=0) as pipe:
        while True:
            left = deadline - time.monotonic()
            if left <= 0 or not select.select([pipe], [], [], left)[0]:
                return None
            piece = pipe.read(4096)
            if not piece:
                break
            data += piece
    answer: dict[str, Any] = json.loads(data) if data else {}
    return answer


def stop(home: str | None = None) -> bool:
    """Stop the server. It finishes what it is doing. False if it was not running."""
    place = Home(home)
    pid = holder(place.lock)
    if pid is None:
        return False
    for number, seconds in ((signal.SIGTERM, STOP_SECONDS), (signal.SIGKILL, 5.0)):
        if not _signal(pid, number):
            return True
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if holder(place.lock) != pid:
                return True
            time.sleep(_PAUSE)
    raise HallwayError(f"process {pid} does not stop")


def _signal(pid: int, number: int) -> bool:
    try:
        os.kill(pid, number)
    except ProcessLookupError:
        return False
    return True


def restart(home: str | None = None) -> None:
    """Start the server again, or for the first time.

    Clients that use ``hallway connect`` do not notice.
    """
    place = Home(home)
    known = status(home)
    before = os.stat(place.log).st_size if os.path.exists(place.log) else 0
    if known is None or not _request(home, RESTART):
        if holder(place.lock) is not None:
            raise HallwayError("the server does not answer. End it with: hallway stop")
        start(home)
        return
    deadline = time.monotonic() + STOP_SECONDS + START_SECONDS
    while time.monotonic() < deadline:
        now = status(home)
        if now is None:
            break
        if now.get("since", known["since"]) != known["since"]:
            return
        time.sleep(_PAUSE)
    lines = "\n".join(last_lines(place.log, 8, after=before))
    raise HallwayError(f"the server did not start again: {lines}")


def status(home: str | None = None) -> dict[str, Any] | None:
    """What the server says about itself. None if it is not running.

    There is only the ``pid`` if it runs, but does not answer. If settings have
    changed, the server notices it now.
    """
    place = Home(home)
    pid = holder(place.lock)
    if pid is None:
        return None
    answer = _request(home, STATUS)
    if answer is None:
        return {"pid": pid} if holder(place.lock) == pid else None
    return answer


def refresh(name: str, home: str | None = None) -> bool:
    """Have the server ask a connector what it offers now. False if it is not running.

    Raises :class:`HallwayError` if the connector does not work.
    """
    if holder(Home(home).lock) is None:
        return False
    try:
        with client(home, timeout=10.0) as asking:
            asking.request(REFRESH, {"name": name}, timeout=120.0)
    except HallwayError as exc:
        raise HallwayError(getattr(exc, "message", None) or str(exc)) from None
    return True


def _request(home: str | None, method: str) -> dict[str, Any] | None:
    """Ask the server. None if there is no answer."""
    from ..client import ClientError

    lock = Home(home).lock
    deadline = time.monotonic() + PATIENCE_SECONDS
    while True:
        try:
            with client(home, timeout=10.0) as asking:
                return asking.request(method)
        except (ClientError, HallwayError, OSError):
            if time.monotonic() > deadline or holder(lock) is None:
                return None
        time.sleep(_PAUSE)


def client(home: str | None = None, **options: Any) -> Client:
    """A client for the server, to use as a context manager.

    The options are those of :class:`hallway.client.Client`.
    """
    from ..client import Client

    return Client.unix(Home(home).socket, **options)
