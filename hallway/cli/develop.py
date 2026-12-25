"""``hallway new``, ``call``, ``tools``, ``enable`` and ``disable``"""

from __future__ import annotations

import json
import os
import sys
import time

from .. import log
from ..device.paths import shorten
from ..errors import HallwayError, RpcError
from ..home import Home
from . import sharing
from .terminal import answer_form, answer_sample, answer_url, report, styled

TYPE_CHECKING = False
if TYPE_CHECKING:
    import argparse
    from typing import Any

    from ..app import Hallway
    from ..registry.registry import Entry


def open_app(
    options: argparse.Namespace, *, reports_failures: bool = False, **more: Any
) -> Hallway:
    """A server like the one that ``serve`` runs, but for a single command.

    ``reports_failures`` says that the command itself mentions broken files. For
    ``more`` see :func:`sharing.build`.
    """
    if not options.log:
        log.configure("info", _report_others if reports_failures else report)
        if more.get("connectors"):  # the command says what is wrong with these
            names = {*more["connectors"], "config"}
            log.configure("info", lambda *what: None if what[1] in names else report(*what))
    # There is nothing to save during a single command.
    app = sharing.build(options, calls_per_minute=0, governor=False, **more)
    # What has happened is a matter for a real server.
    app.events.is_passive = app.connectors.is_passive = True
    app.connectors.on_wait = _announce_wait
    assert app.home is not None
    app.home.create()
    return app


def _announce_wait(name: str) -> None:
    if sys.stderr.isatty():
        print(styled(f"Asking {name} what it offers ...", "dim", sys.stderr), file=sys.stderr)


def _report_others(level: str, component: str, message: str) -> None:
    if not message.startswith("cannot load "):
        report(level, component, message)


# -- new -----------------------------------------------------------------


def new(options: argparse.Namespace) -> int:
    from ..kit import scaffold

    if options.name is None:
        for name, text in scaffold.templates().items():
            print(f"{styled(f'{name:<10}', 'bold')}{text}")
        print("\nUse one with: hallway new NAME --template TEMPLATE")
        return 0
    home = Home(options.home)
    home.create()
    folder = getattr(home, scaffold.place_of(options.template))
    paths = scaffold.create(folder, options.name, options.template, test=options.test)
    for path in paths:
        print(f"Created {styled(shorten(path), 'bold')}")
    name = os.path.splitext(os.path.basename(paths[0]))[0]
    print(f"\nCheck it:  hallway check {name}")
    example = scaffold.example(paths[0])
    if example:
        print(f"Try it:    {example}")
    if options.test:
        print(f"Test it:   python -m unittest discover {shorten(os.path.dirname(paths[1]))}")
    return 0


# -- call ----------------------------------------------------------------


def call(options: argparse.Namespace) -> int:
    arguments = parse_arguments(options.arguments, options.json)
    app = open_app(options)
    interactive = sys.stdin is not None and sys.stdin.isatty()
    piped = {"on_elicit": answer_form, "on_url": answer_url, "on_sample": answer_sample}
    with app, app.client(**piped, on_log=show_log, log_level="debug") as client:
        started = time.perf_counter()
        try:
            result = client.call_tool(
                options.tool, arguments, on_progress=show_progress, timeout=3600
            )
        except RpcError as exc:
            if not app.registry.is_enabled("tool", options.tool):
                raise HallwayError(
                    f"{options.tool} is switched off; use: hallway enable {options.tool}"
                ) from None
            raise HallwayError(exc.message) from None
        took = (time.perf_counter() - started) * 1000
    if options.raw:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        for block in result["content"]:
            print(block["text"] if block["type"] == "text" else summary(block))
    if interactive:
        print(styled(f"({took:.0f} ms)", "dim", sys.stderr), file=sys.stderr)
    return 1 if result.get("isError") else 0


def parse_arguments(pairs: list[str], text: str | None) -> dict[str, Any]:
    arguments: dict[str, Any] = {}
    if text is not None:
        try:
            arguments = json.loads(text)
        except ValueError as exc:
            raise HallwayError(f"--json: {exc}") from None
        if not isinstance(arguments, dict):
            raise HallwayError('--json needs an object, such as {"text": "hello"}')
    for pair in pairs:
        name, equals, value = pair.partition("=")
        if not equals:
            raise HallwayError(f"{pair!r} is not an argument; write NAME=VALUE")
        # Everything is a text here. The server turns it into what the tool
        # needs, just as it does for models that mix up types.
        arguments[name] = value
    return arguments


def summary(block: dict[str, Any]) -> str:
    kind = block["type"]
    if kind in ("image", "audio"):
        return f"[{kind}, {block['mimeType']}, {len(block['data']) * 3 // 4} bytes]"
    if kind == "resource_link":
        return f"[{block['name']}: {block['uri']}]"
    resource = block.get("resource", {})
    return str(resource.get("text", f"[{resource.get('uri')}]"))


def show_progress(done: float, total: float | None, message: str | None) -> None:
    # Without a total, the number says nothing that the message does not.
    amount = f"{done:g} of {total:g} " if total is not None else "" if message else f"{done:g}"
    text = f"  {amount}{message or ''}"
    print(styled(text, "dim", sys.stderr), file=sys.stderr)


def show_log(params: dict[str, Any]) -> None:
    data = params.get("data")
    text = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False)
    print(styled(f"  {params.get('level')}: {text}", "dim", sys.stderr), file=sys.stderr)


# -- tools, enable, disable ----------------------------------------------


def everything(app: Hallway, *kinds: str) -> list[Entry]:
    """All tools, resources and so on, including those that are switched off."""
    found = [entry for s in app.registry.sources() for entry in s.entries if entry.kind in kinds]
    return sorted(found, key=lambda entry: entry.key)


def tools(options: argparse.Namespace) -> int:
    app = open_app(options, reports_failures=True)
    with app:
        entries = everything(app, "tool")
        if options.json:
            shown = [entry.definition for entry in app.registry.entries("tool")]
            print(json.dumps(shown, ensure_ascii=False, indent=2))
            return 0
        wide = max((len(entry.key) for entry in entries), default=0)
        for entry in entries:
            enabled = app.registry.is_enabled("tool", entry.key)
            text = entry.definition.get("description", "").split("\n")[0]
            line = f"{entry.key:<{wide}}  {text if enabled else 'switched off'}"
            print(line if enabled else styled(line, "dim"))
        return show_failures(app)


def show_failures(app: Hallway) -> int:
    """Mention files that cannot be loaded. Returns the exit code."""
    errors = app.registry.status()["errors"]
    texts = [f"{os.path.basename(path)} cannot be loaded: {e}" for path, e in errors.items()]
    texts += app.connectors.problems().values()
    for text in texts:
        print(styled(text, "red", sys.stderr), file=sys.stderr)
    return 1 if texts else 0


def enable(options: argparse.Namespace) -> int:
    return _switch(options, True)


def disable(options: argparse.Namespace) -> int:
    return _switch(options, False)


def _switch(options: argparse.Namespace, on: bool) -> int:
    from ..registry.definitions import KINDS

    app = open_app(options)
    with app:
        kinds = [entry.kind for entry in everything(app, *KINDS) if entry.key == options.name]
        is_known = bool(kinds)
        if not is_known:
            # It may exist only in a server with certain options, such as --phone.
            if "://" in options.name:
                kinds = ["template" if "{" in options.name else "resource"]
            else:
                kinds = ["handler"] if "." in options.name else ["tool", "prompt"]
            if on and all(app.registry.is_enabled(kind, options.name) for kind in kinds):
                raise HallwayError(f"there is nothing named {options.name}")
        for kind in kinds:
            app.registry.set_enabled(kind, options.name, on)
    print(f"{options.name} is {'available again' if on else 'switched off'}.")
    if not is_known:
        print("There is nothing with this name now, but maybe with other options, such as --phone.")
    return 0
