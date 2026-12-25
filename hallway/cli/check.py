"""``hallway check``: what is wrong with plugins, prompts and connectors, or could be better."""

from __future__ import annotations

import os
import time

from .. import log
from ..app import Hallway
from ..connectors.kinds import own_kinds
from ..device.paths import shorten
from ..errors import HallwayError, NotFound
from ..home import Home
from ..protocol.uri import to_path
from ..registry.definitions import KINDS
from .develop import open_app
from .terminal import report, styled, wrap

TYPE_CHECKING = False
if TYPE_CHECKING:
    import argparse
    from typing import Any

    from ..prompts.prompt import TextPrompt

    #: Which file defines what.
    Names = dict[tuple[str, str], str]


def check(options: argparse.Namespace) -> int:
    from ..prompts.files import PromptFolder
    from ..sandbox.plugins import PluginFolder

    if not options.log:
        log.configure("info", report)
    home = Home(options.home)
    home.create()
    folder = PluginFolder(home.plugins, data=home.data)
    paths = [_find(home, name) for name in options.names]
    if not options.names:
        kinds = [os.path.join(home.connectors, f"{kind}.py") for kind in own_kinds(home.connectors)]
        paths = [*folder.units(), *PromptFolder(home.prompts).units(), *kinds]
    if not paths:
        print(f"There is nothing in {shorten(home.plugins)} and {shorten(home.prompts)}.")
        print("Start a plugin with: hallway new NAME")
        return 0
    good = True
    names: Names = {}
    prompts = [path for path in paths if path.endswith(".md")]
    connectors = [path for path in paths if os.path.dirname(path) == home.connectors]
    try:
        for path in paths:
            if path not in (*prompts, *connectors):
                good = _check_plugin(folder, path, names) and good
    finally:
        folder.stop()
    for path in connectors:
        good = _check_connector(path, names) and good
    if prompts:
        with open_app(options, reports_failures=True) as app:
            for path in prompts:
                good = _check_prompt(app, path, names) and good
    return 0 if good else 1


def _find(home: Home, name: str) -> str:
    places = [
        os.path.join(folder, name + suffix)
        for folder in (home.plugins, home.prompts, home.connectors)
        for suffix in ("", ".py", ".md")
    ]
    for path in (*places, name):
        if os.path.isfile(path) or os.path.isfile(os.path.join(path, "__init__.py")):
            return os.path.abspath(path)
    where = f"{shorten(home.plugins)} or {shorten(home.prompts)}"
    raise HallwayError(f"there is no plugin or prompt {name} in {where}")


def _complaint(exc: Exception) -> str:
    """What is wrong. The name of a mistake in Python helps those who look for it."""
    if isinstance(exc, (HallwayError, ValueError)) and not isinstance(exc, SyntaxError):
        return str(exc)
    return f"{type(exc).__name__}: {exc}"


def _is_new(names: Names, kind: str, key: str, path: str) -> None:
    """Complain if another file defines the same."""
    other = names.setdefault((kind, key), path)
    if other != path:
        text = f"{os.path.basename(other)} also has a {kind} named {key}. Rename one of them."
        print(styled(wrap(text, "  "), "red"))


def _hint(text: str) -> None:
    print(styled(wrap(f"* {text}", "    "), "yellow"))


def _signature(name: str, schema: dict[str, Any]) -> str:
    required = schema.get("required", ())
    shown = [part if part in required else f"[{part}]" for part in schema.get("properties", {})]
    return f"  {styled(name, 'bold')}({', '.join(shown)})"


# -- plugins -------------------------------------------------------------


def _check_plugin(folder: Any, path: str, names: Names) -> bool:
    from ..kit.loader import read_needs
    from ..registry import definitions

    print(styled(os.path.basename(path), "bold"))
    started = time.perf_counter()
    try:
        plugin = folder.plugin(path, folder.fingerprint(path), read_needs(path))
        ready = folder.sandbox.load(plugin)
        items = [
            (item["kind"], definitions.check(item["kind"], item["definition"]), item["extra"])
            for item in ready["items"]
        ]
    except Exception as exc:
        print(styled(wrap(_complaint(exc), "  "), "red"))
        return False
    took = (time.perf_counter() - started) * 1000
    memory = f", {ready['rss'] / 1024:.0f} MB" if ready.get("rss") else ""
    print(f"  starts in {took:.0f} ms{memory}")
    rights = plugin.needs.describe()
    print(wrap(f"may {'; '.join(rights) or 'only use its own folder'}", "  "))
    if not items:
        print(styled("  It offers nothing. Is there an @tool missing?", "yellow"))
    for kind, definition, extra in items:
        key = definition[KINDS[kind].key]
        _is_new(names, kind, key, path)
        print()
        _describe(kind, key, definition, extra)
    print()
    return True


def _describe(kind: str, key: str, definition: dict[str, Any], extra: dict[str, Any]) -> None:
    if kind == "tool":
        _describe_tool(key, definition)
        return
    if kind == "handler":
        print(_signature(key, definition["inputSchema"]))
        events = ", ".join(definition["events"])
        text = f"is called by a server when this happens: {events}"
        print(styled(wrap(text, "    "), "dim"))
        if definition.get("description"):
            print(wrap(definition["description"], "    "))
        return
    if kind == "prompt":
        print(f"{_signature(key, extra['arguments'])}, a prompt")
    else:
        print(f"  {styled(key, 'bold')} (resource)")
    if definition.get("description"):
        print(wrap(definition["description"], "    "))
    else:
        _hint("Say in a docstring what it is.")


def _describe_tool(name: str, definition: dict[str, Any]) -> None:
    print(_signature(name, definition["inputSchema"]))
    if definition.get("description"):
        print(wrap(definition["description"], "    "))
    _weigh_tool(definition)


def _weigh_tool(definition: dict[str, Any], what: str = "takes") -> None:
    from ..tools.advice import advice, tokens

    print(styled(f"    {what} about {tokens(definition)} tokens of the model's memory", "dim"))
    for line in advice(definition):
        _hint(line)


# -- connectors ----------------------------------------------------------


def _check_connector(path: str, names: Names) -> bool:
    """Look at the class, without connecting to anything."""
    from ..connectors import kinds
    from ..connectors.base import Connector, settings_of
    from ..connectors.manager import full_address, full_name
    from ..registry import definitions

    print(styled(os.path.basename(path), "bold"))
    name = os.path.splitext(os.path.basename(path))[0]
    try:
        cls = kinds.load(path)
        settings = settings_of(cls).schema
        # Its methods are enough. It cannot be created without its settings.
        items = Connector.items(object.__new__(cls))
        found = []
        for item in items:
            definition = item.definition()
            if item.kind in ("tool", "prompt"):
                definition = {**definition, "name": full_name(name, definition["name"])}
            for key in {"uri", "uriTemplate"} & definition.keys():
                definition = {**definition, key: full_address(name, definition[key])}
            found.append((item.kind, definitions.check(item.kind, definition), item.extra()))
    except Exception as exc:
        print(styled(wrap(_complaint(exc), "  "), "red"))
        return False
    print("  runs inside the server, so it may do whatever you may do")
    properties = settings.get("properties", {})
    required = settings.get("required", ())
    for setting in properties:
        needed = " (needed)" if setting in required else ""
        print(
            wrap(f"setting {setting}{needed}: {properties[setting].get('description', '')}", "  ")
        )
    for kind, definition, extra in found:
        key = definition[KINDS[kind].key]
        _is_new(names, kind, key, path)
        print()
        _describe(kind, key, definition, extra)
    print()
    return True


# -- prompts -------------------------------------------------------------


def _check_prompt(app: Hallway, path: str, names: Names) -> bool:
    from ..prompts.files import read_prompt
    from ..registry import definitions

    print(styled(os.path.basename(path), "bold"))
    try:
        prompt = read_prompt(path, is_named=True)
        definition = definitions.check("prompt", prompt.definition())
    except Exception as exc:
        print(styled(wrap(_complaint(exc), "  "), "red"))
        return False
    _is_new(names, "prompt", prompt.name, path)
    print(_signature(prompt.name, prompt.extra()["arguments"]))
    if definition.get("description"):
        print(wrap(definition["description"], "    "))
    else:
        _hint("Say in its header what it is good for, such as: description: Plans my day")
    steps = prompt.template.steps
    if steps:
        text = f"asks a language model for {', '.join(steps)}"
        print(styled(wrap(f"{text}; without one, it describes these steps", "    "), "dim"))
    problems = _wrong_uses(app, prompt)
    for problem in problems:
        print(styled(wrap(problem, "    "), "red"))
    tool = app.registry.get("tool", prompt.name) if prompt.tool else None
    if tool is not None:
        _weigh_tool(tool.definition, "is a tool as well, which takes")
    print()
    return not problems


def _wrong_uses(app: Hallway, prompt: TextPrompt) -> list[str]:
    """What the prompt wants to use, but cannot."""
    found = []
    for function, name, line in prompt.template.calls:
        problem = None if name is None else _why_not(app, function, name)
        if problem is not None:
            found.append(f"line {line}: {problem}")
    if found:
        found.append("(More may be there with other options, such as --read or --phone.)")
    return found


def _why_not(app: Hallway, function: str, name: str) -> str | None:
    from ..prompts.filters import similar

    if function == "read":
        try:
            address = app.resources.address(name)
            app.resources.find(address)
        except NotFound as exc:
            return str(exc)
        file = to_path(address)
        return None if file is None or os.path.exists(file) else f"There is no {name}"
    kind = {"call": "tool", "prompt": "prompt"}.get(function)
    if kind is None:
        return None
    entry = app.registry.get(kind, name)
    if entry is None:
        hint = similar(name, [other.key for other in app.registry.entries(kind)])
        return f"There is no {kind} {name}{hint}"
    if not entry.is_harmless:
        return f"The tool {name} may change something, so a prompt cannot call it."
    return None
