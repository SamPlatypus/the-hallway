"""``hallway start``, ``stop``, ``restart``, ``status``, ``logs``, ``connect``, ``autostart``"""

from __future__ import annotations

import os
import sys

from ..errors import HallwayError

TYPE_CHECKING = False
if TYPE_CHECKING:
    import argparse
    from typing import Any, TextIO

    from ..home import Home

_NOT_RUNNING = 3  # what "service NAME status" returns


def start(options: argparse.Namespace) -> int:
    if options.foreground:
        from ..background.daemon import run

        return run(options.home, level=options.log)
    from ..background import control

    if not control.start(options.home, level=options.log):
        print("The server is running already.")
    return status(options)


def stop(options: argparse.Namespace) -> int:
    from ..background import control

    print("Stopped." if control.stop(options.home) else "No server was running.")
    return 0


def restart(options: argparse.Namespace) -> int:
    from ..background import control

    control.restart(options.home)
    return status(options)


# -- status --------------------------------------------------------------


def status(options: argparse.Namespace) -> int:
    from ..background import control
    from ..home import Home

    home = Home(options.home)
    facts = control.status(options.home)
    if getattr(options, "json", False):
        import json

        print(json.dumps(facts, indent=2, ensure_ascii=False))
    elif facts is None:
        _explain_absence(home)
    elif "since" not in facts:
        print(f"Process {facts['pid']} runs, but it does not answer. See: hallway logs")
    else:
        for line in _describe(home, facts):
            print(line)
    return _NOT_RUNNING if facts is None else 0


def _explain_absence(home: Home) -> None:
    from ..background.logfile import last_lines
    from .terminal import styled

    print("Not running. Start it with: hallway start")
    last = last_lines(home.log, 1)
    if last and " stopped" not in last[0]:
        # Android ends programs without a word, so this is all that is known.
        print(styled(f"The last line of its log: {last[0]}", "dim"))


def _describe(home: Home, facts: dict[str, Any]) -> list[str]:
    import time

    from ..device.paths import shorten
    from .terminal import styled

    def row(name: str, text: str) -> str:
        return f"  {name:<9}{text}"

    seconds = time.time() - facts["since"]
    since = "since a moment ago" if seconds < 60 else f"for {_duration(seconds)}"
    lines = [f"Running {since}, as process {facts['pid']}"]
    for endpoint in facts["endpoints"]:
        if endpoint["type"] == "http":
            note = "password: hallway token" if facts["password"] else "without a password"
            lines.append(row("HTTP", f"{endpoint['url']}  ({note})"))
        else:
            lines.append(row("Socket", shorten(endpoint["path"])))
    offers = facts["offers"]
    names = {"tools": "tool", "resources": "resource", "prompts": "prompt"}
    counts = {**offers, "resources": offers["resources"] + offers["templates"]}
    lines.append(row("Offers", ", ".join(_count(counts[key], one) for key, one in names.items())))
    if offers["handlers"]:
        lines.append(row("Events", f"{_count(offers['handlers'], 'handler')} waiting"))
    plugged = [name for name, each in facts["connectors"].items() if each["state"] != "off"]
    if plugged:
        lines.append(row("Plugged", ", ".join(plugged)))
    lines.append(row("Clients", str(facts["clients"])))
    memory = f"{facts['memory_kb'] >> 10} MB"
    processes = facts["processes"]
    if processes:
        more = sum(each["memory_kb"] for each in processes) >> 10
        memory += f", and {more} MB for {_count(len(processes), 'plugin process', 'es')}"
    lines.append(row("Memory", memory))
    power = facts["power"] or {}
    battery = power.get("battery") or {}
    if "percent" in battery:
        charging = ", charging" if battery.get("charging") else ""
        lines.append(row("Battery", f"{battery['percent']:.0f} %{charging}"))
    reasons = [power[name] for name in ("saving", "tight") if power.get(name)]
    if reasons:
        lines.append(row("Saving", f"because {' and '.join(reasons)}"))
    for name, problem in facts["problems"].items():
        is_named = name in problem or name.startswith("connectors.")
        text = problem if is_named else f"{shorten(name)}: {problem}"
        lines.append(styled(row("Problem", text), "red"))
    return lines


def _count(number: int, name: str, plural: str = "s") -> str:
    return f"{number} {name}{'' if number == 1 else plural}"


def _duration(seconds: float) -> str:
    size, name = next(
        (size, name)
        for size, name in ((86400, "day"), (3600, "hour"), (60, "minute"))
        if seconds >= size
    )
    return _count(int(seconds // size), name)


# -- logs ----------------------------------------------------------------


def logs(options: argparse.Namespace) -> int:
    from collections import deque

    from ..background.logfile import before
    from ..home import Home

    path = Home(options.home).log
    lines: deque[str] = deque(maxlen=max(0, options.lines))
    older = _open(before(path))
    if older is not None:
        with older:
            lines.extend(older)
    file = _open(path)
    if file is None and not options.follow:
        print("There is no log yet.")
        return 0
    if file is not None:
        lines.extend(file)
    sys.stdout.writelines(lines)
    if options.follow:
        _follow(path, file)
    return 0


def _open(path: str) -> TextIO | None:
    try:
        return open(path, encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return None


def _follow(path: str, file: TextIO | None) -> None:
    """Show what is added, also after another file has taken its place."""
    import time

    while True:
        text = "" if file is None else file.read()
        sys.stdout.write(text)
        sys.stdout.flush()
        if text:
            continue
        try:
            is_same = file is not None and os.path.samestat(os.fstat(file.fileno()), os.stat(path))
        except FileNotFoundError:
            is_same = True  # there will be another one soon
        if not is_same:
            if file is not None:
                file.close()
            file = _open(path)
            if file is not None:
                continue
        time.sleep(0.5)


# -- connect -------------------------------------------------------------


def connect(options: argparse.Namespace) -> int:
    return connect_to(options.home)


def connect_to(path: str | None) -> int:
    from ..background.bridge import Bridge, connector
    from ..home import Home

    home = Home(path)
    join = connector(home)
    try:
        first = join(True)
    except HallwayError as exc:
        # Such as on a system where an app must not start programs.
        print(f"hallway: {exc}. This process serves the client by itself", file=sys.stderr)
        from . import main

        return main(["serve", "--home", home.path])
    if os.isatty(0):
        print("This passes on what a program that speaks MCP says to it.", file=sys.stderr)
    return Bridge(join).run(first)


# -- autostart -----------------------------------------------------------


def autostart(options: argparse.Namespace) -> int:
    from ..background import autostart as boot
    from ..device.paths import shorten
    from ..home import Home

    if options.switch == "off":
        print("The server does not start by itself any more." if boot.turn_off() else "It was off.")
    elif options.switch == "on":
        path = boot.turn_on(Home(options.home), minutes=options.every or 0)
        print(f"The server starts with the phone from now on ({shorten(path)}).")
        if options.every:
            print(f"Android looks after it every {options.every} minutes.")
        print(
            "\nThis needs the app Termux:Boot, from where you got Termux, such as F-Droid. Open it "
            "once.\nThen turn off the battery optimization of Termux and Termux:Boot in the "
            "settings of Android."
        )
    else:
        print(f"on ({shorten(boot.script())})" if boot.is_on() else "off")
    return 0
