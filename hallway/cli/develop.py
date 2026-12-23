"""``hallway new``, ``check``, ``call``, ``tools``, ``enable`` and ``disable``"""

from __future__ import annotations

import json
import os
import sys
import time

from .. import log
from ..app import Hallway, Home
from ..errors import HallwayError, RpcError
from . import sharing
from .terminal import answer_form, answer_sample, answer_url, report, styled, wrap

TYPE_CHECKING = False
if TYPE_CHECKING:
    import argparse
    from typing import Any

    from ..registry.registry import Entry


def open_app(options: argparse.Namespace) -> Hallway:
    """A server like the one that ``serve`` runs, but for a single command."""
    if not options.log:
        log.configure("info", report)
    app = Hallway(home=options.home or "", builtin=True, calls_per_minute=0)
    assert app.home is not None
    app.home.create()
    if hasattr(options, "read"):
        sharing.apply(app, options)
    return app


def _shown(path: str) -> str:
    """A path the way a person writes it."""
    home = os.path.join(os.path.expanduser("~"), "")
    return "~/" + path[len(home) :] if path.startswith(home) else path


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
    paths = scaffold.create(home.plugins, options.name, options.template, test=options.test)
    for path in paths:
        print(f"Created {styled(_shown(path), 'bold')}")
    name = os.path.splitext(os.path.basename(paths[0]))[0]
    print(f"\nCheck it:  hallway check {name}")
    example = scaffold.example(paths[0])
    if example:
        print(f"Try it:    {example}")
    if options.test:
        folder = _shown(os.path.dirname(paths[1]))
        print(f"Test it:   python -m unittest discover {folder}")
    return 0


# -- check ---------------------------------------------------------------


def check(options: argparse.Namespace) -> int:
    from ..registry.definitions import KINDS
    from ..sandbox.plugins import PluginFolder

    if not options.log:
        log.configure("info", report)
    home = Home(options.home)
    home.create()
    folder = PluginFolder(home.plugins, data=home.data)
    paths = [_find_plugin(folder, name) for name in options.plugins] or folder.units()
    if not paths:
        print(f"There are no plugins in {_shown(home.plugins)}. Start one with: hallway new NAME")
        return 0
    good = True
    names: dict[tuple[str, str], str] = {}
    try:
        for path in paths:
            good = _check_plugin(folder, path, names, KINDS) and good
    finally:
        folder.stop()
    return 0 if good else 1


def _find_plugin(folder: Any, name: str) -> str:
    for path in (os.path.join(folder.path, name), os.path.join(folder.path, f"{name}.py"), name):
        if os.path.isfile(path) or os.path.isfile(os.path.join(path, "__init__.py")):
            return os.path.abspath(path)
    raise HallwayError(f"there is no plugin {name} in {_shown(folder.path)}")


def _check_plugin(folder: Any, path: str, names: dict[tuple[str, str], str], kinds: Any) -> bool:
    from ..kit.loader import read_needs
    from ..registry import definitions

    print(styled(os.path.basename(path), "bold"))
    started = time.perf_counter()
    try:
        plugin = folder.plugin(path, folder.fingerprint(path), read_needs(path))
        ready = folder.sandbox.load(plugin)
        items = [
            (item["kind"], definitions.check(item["kind"], item["definition"]))
            for item in ready["items"]
        ]
    except Exception as exc:
        text = str(exc)
        if not isinstance(exc, (HallwayError, ValueError)) or isinstance(exc, SyntaxError):
            text = f"{type(exc).__name__}: {text}"
        print(styled(wrap(text, "  "), "red"))
        return False
    took = (time.perf_counter() - started) * 1000
    memory = f", {ready['rss'] / 1024:.0f} MB" if ready.get("rss") else ""
    print(f"  starts in {took:.0f} ms{memory}")
    rights = plugin.needs.describe()
    print(wrap(f"may {'; '.join(rights) or 'only use its own folder'}", "  "))
    if not items:
        print(styled("  It offers nothing. Is there an @tool missing?", "yellow"))
    for kind, definition in items:
        key = definition[kinds[kind].key]
        other = names.setdefault((kind, key), path)
        if other != path:
            text = f"{os.path.basename(other)} also has a {kind} named {key}. Rename one of them."
            print(styled(wrap(text, "  "), "red"))
        _describe(kind, key, definition)
    print()
    return True


def _describe(kind: str, key: str, definition: dict[str, Any]) -> None:
    print()
    if kind != "tool":
        print(f"  {styled(key, 'bold')} ({'resource' if kind == 'template' else kind})")
        if definition.get("description"):
            print(wrap(definition["description"], "    "))
        else:
            print(styled(wrap("* Say in a docstring what it is.", "    "), "yellow"))
        return
    from ..tools.advice import advice, tokens

    schema = definition["inputSchema"]
    required = schema.get("required", ())
    parameters = [
        name if name in required else f"[{name}]" for name in schema.get("properties", {})
    ]
    print(f"  {styled(key, 'bold')}({', '.join(parameters)})")
    if definition.get("description"):
        print(wrap(definition["description"], "    "))
    print(styled(f"    takes about {tokens(definition)} tokens of the model's memory", "dim"))
    for line in advice(definition):
        print(styled(wrap(f"* {line}", "    "), "yellow"))


# -- call ----------------------------------------------------------------


def call(options: argparse.Namespace) -> int:
    arguments = _parse_arguments(options.arguments, options.json)
    app = open_app(options)
    interactive = sys.stdin is not None and sys.stdin.isatty()
    piped = {"on_elicit": answer_form, "on_url": answer_url, "on_sample": answer_sample}
    with app, app.client(**piped, on_log=_show_log, log_level="debug") as client:
        started = time.perf_counter()
        try:
            result = client.call_tool(
                options.tool, arguments, on_progress=_show_progress, timeout=3600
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
            print(block["text"] if block["type"] == "text" else _summary(block))
    if interactive:
        print(styled(f"({took:.0f} ms)", "dim", sys.stderr), file=sys.stderr)
    return 1 if result.get("isError") else 0


def _parse_arguments(pairs: list[str], text: str | None) -> dict[str, Any]:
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


def _summary(block: dict[str, Any]) -> str:
    kind = block["type"]
    if kind in ("image", "audio"):
        return f"[{kind}, {block['mimeType']}, {len(block['data']) * 3 // 4} bytes]"
    if kind == "resource_link":
        return f"[{block['name']}: {block['uri']}]"
    resource = block.get("resource", {})
    return str(resource.get("text", f"[{resource.get('uri')}]"))


def _show_progress(done: float, total: float | None, message: str | None) -> None:
    amount = f"{done:g}" if total is None else f"{done:g} of {total:g}"
    text = f"  {amount} {message or ''}".rstrip()
    print(styled(text, "dim", sys.stderr), file=sys.stderr)


def _show_log(params: dict[str, Any]) -> None:
    data = params.get("data")
    text = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False)
    print(styled(f"  {params.get('level')}: {text}", "dim", sys.stderr), file=sys.stderr)


# -- tools, enable, disable ----------------------------------------------


def everything(app: Hallway, *kinds: str) -> list[Entry]:
    """All tools, resources and so on, including those that are switched off."""
    found = [entry for s in app.registry.sources() for entry in s.entries if entry.kind in kinds]
    return sorted(found, key=lambda entry: entry.key)


def tools(options: argparse.Namespace) -> int:
    app = open_app(options)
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
    """Mention plugins that cannot be loaded. Returns the exit code."""
    errors = app.registry.status()["errors"]
    for path, error in errors.items():
        text = f"{os.path.basename(path)} cannot be loaded: {error}"
        print(styled(text, "red", sys.stderr), file=sys.stderr)
    return 1 if errors else 0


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
                kinds = ["tool", "prompt"]
            if on and all(app.registry.is_enabled(kind, options.name) for kind in kinds):
                raise HallwayError(f"there is nothing named {options.name}")
        for kind in kinds:
            app.registry.set_enabled(kind, options.name, on)
    print(f"{options.name} is {'available again' if on else 'switched off'}.")
    if not is_known:
        print("There is nothing with this name now, but maybe with other options, such as --phone.")
    return 0
