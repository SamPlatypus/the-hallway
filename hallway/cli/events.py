"""``hallway emit`` and ``hallway events``"""

from __future__ import annotations

import json
import sys
import time

from ..events.journal import EventLog
from ..home import Home
from .terminal import styled

TYPE_CHECKING = False
if TYPE_CHECKING:
    import argparse
    from typing import Any

    from ..events.event import Event


def emit(options: argparse.Namespace) -> int:
    from .develop import parse_arguments

    home = Home(options.home)
    home.create()
    data = {
        name: _guess(value) if isinstance(value, str) else value
        for name, value in parse_arguments(options.data, None).items()
    }
    if options.json is not None:
        data = {**parse_arguments([], options.json), **data}
    log = EventLog(home.events)
    event = log.emit(options.event, data, source=options.source)
    log.close()
    if options.no_wait or _has_server(home):
        return 0
    return _handle(options, event)


def _guess(text: str) -> Any:
    """A number and the like, if that is what it looks like."""
    try:
        value = json.loads(text)
    except ValueError:
        return text
    return text if isinstance(value, str) else value


def _has_server(home: Home) -> bool:
    """Whether some server of this home will call the handlers."""
    import os

    from ..background.lock import holder

    return holder(home.lock) is not None or holder(os.path.join(home.events, "lock")) is not None


def _handle(options: argparse.Namespace, event: Event) -> int:
    """Call the handlers here, because there is no server that could do it."""
    from .develop import open_app

    called: list[dict[str, Any]] = []
    app = open_app(options)
    app.events.is_passive = False
    app.server.observe(lambda kind, facts: called.append(facts) if kind == "handler" else None)
    with app:
        app.events.wait()
        known = app.events.log.handlers()
    mine = [facts for facts in called if facts["event"] == event.name]
    for facts in mine:
        if facts["failed"]:
            print(styled(f"{facts['name']} failed: {known[facts['name']]['error']}", "red"))
        else:
            print(f"{facts['name']} was called ({facts['ms']:.0f} ms)")
    if not mine:
        print(f"No handler is waiting for {event.name}.")
    return 1 if any(facts["failed"] for facts in mine) else 0


def events(options: argparse.Namespace) -> int:
    if options.handlers:
        return _handlers(options)
    home = Home(options.home)
    home.create()
    log = EventLog(home.events)
    show = _as_json if options.json else _as_line
    last = log.last_id()
    for event in log.recent(*options.names, limit=options.limit):
        print(show(event), flush=True)
    if not options.follow:
        if last == 0 and sys.stdout.isatty():
            print("Nothing has happened yet. Try: hallway emit test.hello name=Ada")
        return 0
    for event in log.follow(*options.names, last=last):
        print(show(event), flush=True)
    return 0


def _as_json(event: Event) -> str:
    return json.dumps(event.to_dict(), ensure_ascii=False)


def _as_line(event: Event) -> str:
    moment = time.localtime(event.time)
    is_today = moment[:3] == time.localtime()[:3]
    when = time.strftime("%H:%M:%S" if is_today else "%Y-%m-%d %H:%M:%S", moment)
    line = f"{styled(when, 'dim')}  {styled(event.name, 'bold')}"
    for name, value in event.data.items():
        shown = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        line += f"  {name}={shown}"
    return line + (styled(f"  ({event.source})", "dim") if event.source else "")


def _handlers(options: argparse.Namespace) -> int:
    from .develop import everything, open_app, show_failures

    app = open_app(options, reports_failures=True)
    with app:
        known = app.events.log.handlers()
        entries = everything(app, "handler")
        if options.json:
            shown = [{**entry.definition, **known.get(entry.key, {})} for entry in entries]
            print(json.dumps(shown, ensure_ascii=False, indent=2))
            return 0
        for entry in entries:
            print(f"{styled(entry.key, 'bold')}  for {', '.join(entry.definition['events'])}")
            print(f"  {_history(known.get(entry.key, {}))}")
            if not app.registry.is_enabled("handler", entry.key):
                print(styled(f"  switched off; use: hallway enable {entry.key}", "yellow"))
        if not entries:
            print("There are none yet. Start one with: hallway new NAME --template event")
        return show_failures(app)


def _history(facts: dict[str, Any]) -> str:
    runs = facts.get("runs", 0)
    text = "not called yet" if not runs else "called once" if runs == 1 else f"called {runs} times"
    if facts.get("error"):
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(facts["failed_at"]))
        text += styled(f", failed on {when}: {facts['error']}", "red")
    return text
