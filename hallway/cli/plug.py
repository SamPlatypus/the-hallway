"""``hallway plug`` and ``unplug``"""

from __future__ import annotations

import json
import os
import re
import sys

from ..connectors import kinds
from ..connectors.base import read_settings, settings_of, unknown_setting
from ..connectors.manager import NAME, filled_in
from ..device.paths import is_place, shorten
from ..errors import ConfigError, HallwayError
from .settings import open_settings
from .terminal import styled, tell_server, width, wrap

TYPE_CHECKING = False
if TYPE_CHECKING:
    import argparse
    from typing import Any

    from ..app import Hallway
    from ..config import Config
    from ..connectors.base import Connector
    from ..connectors.manager import Plug
    from ..home import Home

    Settings = dict[str, Any]

_PAIR = re.compile(r"[A-Za-z_][\w.-]*=")
#: Where other programs keep their MCP servers in their settings.
_GROUPS = ("mcpServers", "servers", "mcp_servers", "context_servers")
#: What VS Code asks the user for, or takes from the environment.
_VARIABLE = re.compile(r"\$\{(?:env|input):([^}]+)\}")
#: A time limit from here on cannot be meant in seconds. Some programs count in ms.
_MILLISECONDS = 1000
_STATES = {"new": "not tried yet", "starting": "is just starting", "open": "open"}
#: A small model that has more tools than this often picks the wrong one.
_MANY_TOOLS = 12


def plug(options: argparse.Namespace) -> int:
    home, config = open_settings(options)
    if options.about:
        return _explain(options.about, home)
    if options.json is not None:
        wanted = _pasted(options, home)
    elif options.name is None:
        return _list(options, home)
    else:
        wanted = {options.name: _asked_for(options, home, config)}
    known = config["connectors"]
    failed = []
    waits = False
    app = _open(options, wanted)
    with app:
        for name, settings in wanted.items():
            problem = "" if settings.get("disabled") else _try(app, name)
            if problem:
                print(styled(problem, "red", sys.stderr), file=sys.stderr)
            if problem and not options.anyway:
                failed.append(name)
                continue
            config.plug(name, settings)
            status = app.connectors.status().get(name, {})
            waits = waits or "sends" in status
            _show(app, name, status)
        number = len(app.registry.entries("tool"))
    if failed:
        print(f"Not plugged in: {', '.join(failed)}. To do it anyway, add --anyway")
    if len(failed) == len(wanted):
        return 1
    config.write()
    if number > _MANY_TOOLS and any(_has_tools(app, name) for name in wanted):
        text = (
            f"There are {number} tools now. Small models get confused by more than about "
            f"{_MANY_TOOLS}. Choose some with: hallway plug NAME tools=TOOL,TOOL"
        )
        print(styled(wrap(text), "yellow"))
    if waits:
        _mention_server(home)
    now = config["connectors"]
    code = _tell(home, {name: known.get(name) != now[name] for name in wanted if name in now})
    return 1 if failed else code


def _open(options: argparse.Namespace, wanted: dict[str, Settings] | None = None) -> Hallway:
    from .develop import open_app

    app = open_app(options, connectors=wanted)
    app.connectors.is_curious = False  # the others do not matter now
    return app


def _try(app: Hallway, name: str) -> str:
    """Open it. Returns what is wrong with it."""
    assert app.manifest is not None
    problem = app.manifest.problems.get(f"connectors.{name}")
    if problem:
        return problem
    if sys.stderr.isatty():
        print(styled(f"Trying {name} ...", "dim", sys.stderr), file=sys.stderr)
    try:
        app.connectors.refresh(name, is_patient=True)
    except HallwayError as exc:
        return str(exc)
    plug = _find(app, name)
    missing = plug.missing() if plug is not None else []
    if plug is not None and missing:
        others = f". Others are: {', '.join(plug.left_out())}" if plug.left_out() else ""
        return f"{name} has no tool {' or '.join(missing)}{others}"
    return ""


def _find(app: Hallway, name: str) -> Plug | None:
    return next((each for each in app.connectors.plugs() if each.name == name), None)


def _has_tools(app: Hallway, name: str) -> bool:
    return "tools" in app.connectors.status().get(name, {}).get("offers", {})


def _mention_server(home: Home) -> None:
    from ..background.lock import holder

    if holder(home.lock) is None:
        print(
            wrap("It waits for that only while a server is running. Start one with: hallway start")
        )


def _tell(home: Home, plugged: dict[str, bool]) -> int:
    """Say what the server in the background makes of them. The values say what is new."""
    from ..background import control

    for name, is_new in plugged.items():
        if is_new:
            continue
        try:  # it sees no difference, so it has to be asked to look
            control.refresh(name, home.path)
        except HallwayError as exc:
            print(styled(f"The server in the background: {exc}", "red"))
            return 1
    return tell_server(home, only=[f"connectors.{name}" for name in plugged])


# -- what the arguments mean ---------------------------------------------


def _asked_for(options: argparse.Namespace, home: Home, config: Config) -> Settings:
    """The settings of a connector, as the command describes them."""
    if not NAME.fullmatch(options.name):
        raise ConfigError(f"{options.name!r} cannot be a name. Such as: my-lamp")
    pairs = [each for each in options.settings if _PAIR.match(each)]
    others = [each for each in options.settings if each not in pairs]
    if len(others) + bool(options.more) > 1:
        raise ConfigError(
            f"{(others[1:] or others)[0]} is too much. After the name comes one address, one kind, "
            "or -- and a command. Settings look like NAME=VALUE"
        )
    settings: Settings
    if options.more:
        settings = {"command": options.more[0], "args": options.more[1:]}
    elif others:
        settings = _described(others[0])
    else:
        settings = dict(config["connectors"].get(options.name, {}))
    given = dict(each.split("=", 1) for each in pairs)
    try:
        # What counts for requests.switch=... is that there are requests.
        whole = {**settings, **{key.partition(".")[0]: text for key, text in given.items()}}
        kind = kinds.kind_of(options.name, whole, home.connectors)
    except ConfigError:
        raise ConfigError(
            f"it is not clear what {options.name} is. After the name comes its address, or -- and "
            f"a command, or one of these: {', '.join(kinds.available(home.connectors))}"
        ) from None
    cls, _ = kinds.find(kind, home.connectors)
    schema = _schema(cls)
    for key, text in given.items():
        name, _, inner = key.partition(".")
        if name not in schema:
            raise ConfigError(unknown_setting(cls, name))
        _set(settings, name, inner, text, schema[name])
    _refer_to_folder(settings, schema)
    _check(options.name, cls, settings)
    return settings


def _described(text: str) -> Settings:
    """What a single word after the name means."""
    import stat

    from ..device.paths import expand_path

    if "://" in text:
        return {"url": text}
    try:
        if stat.S_ISSOCK(os.stat(expand_path(text)).st_mode):
            return {"socket": shorten(os.path.abspath(expand_path(text)))}
    except (OSError, HallwayError):
        pass
    return {"use": text}


def _schema(cls: type[Connector]) -> dict[str, Any]:
    """All settings of a kind, with those that every connector has."""
    return {**kinds.COMMON["properties"], **settings_of(cls).schema.get("properties", {})}


def _set(settings: Settings, name: str, inner: str, text: str, schema: dict[str, Any]) -> None:
    """Change one setting. Nothing behind ``=`` takes it away."""
    from ..config import parse

    if inner:
        group = dict(settings.get(name) or {})
        if text:
            group[inner] = json.loads(text) if text.startswith("{") else text
        else:
            group.pop(inner, None)
        settings[name] = group
    elif text:
        settings[name] = parse(text, schema)
    else:
        settings.pop(name, None)


def _refer_to_folder(settings: Settings, schema: dict[str, Any]) -> None:
    """Make it work from everywhere, although it may mention files in this folder."""
    here = os.getcwd()
    for name, each in schema.items():
        path = settings.get(name)
        if each.get("format") == "path" and isinstance(path, str) and not _is_complete(path):
            settings[name] = shorten(os.path.normpath(os.path.join(here, path)))
    if "cwd" not in schema or "cwd" in settings or here == os.path.expanduser("~"):
        return
    command = settings.get("run") or settings.get("command") or []
    if isinstance(command, str):
        import shlex

        command = shlex.split(command)
    words = [*command, *settings.get("args", ())]
    if any(isinstance(w, str) and not _is_complete(w) and os.path.exists(w) for w in words):
        settings["cwd"] = shorten(here)


def _is_complete(path: str) -> bool:
    return path.startswith(("/", "~", "$")) or is_place(path)


def _check(name: str, cls: type[Connector], settings: Settings) -> None:
    """Raises :class:`ConfigError` if the settings make no sense, whatever is there."""
    _, own = kinds.split(settings)
    try:
        read_settings(cls, own)
        try:
            _, own = kinds.split(filled_in(settings))
        except ConfigError:
            return  # a variable is missing, which is a matter for the trial
        cls(**own)
    except ConfigError as exc:
        raise ConfigError(f"{name}: {exc}") from None


def _pasted(options: argparse.Namespace, home: Home) -> dict[str, Settings]:
    """What the documentation of an MCP server says for other programs."""
    text = options.json
    if text == "-":
        if sys.stdin.isatty():
            print("Paste it here, and then press Ctrl+D on an empty line:", file=sys.stderr)
        text = sys.stdin.read()
    try:
        given = json.loads(text)
    except ValueError as exc:
        raise ConfigError(f"this is not JSON: {exc}") from None
    if isinstance(given, dict):
        given = next((given[group] for group in _GROUPS if group in given), given)
    if isinstance(given, dict) and any(isinstance(each, str) for each in given.values()):
        given = {options.name or "server": given}  # just one, without its name
    if not isinstance(given, dict) or not all(isinstance(each, dict) for each in given.values()):
        raise ConfigError('this is not like {"mcpServers": {"name": {"command": ...}}}')
    if options.name and len(given) == 1:
        given = {options.name: next(iter(given.values()))}
    found = {}
    for given_name, given_settings in given.items():
        name = re.sub(r"[^A-Za-z0-9_-]+", "-", given_name.rpartition("/")[2])[:40].strip("-_")
        if not name:
            raise ConfigError(f"{given_name!r} cannot be a name. Such as: my-lamp")
        found[name] = _adapted(name, given_settings, home)
    return found


def _adapted(name: str, given: Settings, home: Home) -> Settings:
    """Leave out what only other programs understand."""
    settings = json.loads(_VARIABLE.sub(_as_variable, json.dumps(given)))
    cls, _ = kinds.find(kinds.kind_of(name, settings, home.connectors), home.connectors)
    schema = _schema(cls)
    unknown = [key for key in settings if key not in schema]
    if unknown:
        print(styled(f"{name}: ignored {', '.join(unknown)}", "dim", sys.stderr), file=sys.stderr)
    settings = {key: value for key, value in settings.items() if key in schema}
    seconds = settings.get("timeout")
    if isinstance(seconds, (int, float)) and seconds >= _MILLISECONDS:
        settings["timeout"] = seconds / 1000
    _refer_to_folder(settings, schema)
    _check(name, cls, settings)
    return settings


def _as_variable(found: re.Match[str]) -> str:
    """``${input:api-key}`` becomes ``$API_KEY``, for which there is ``hallway secret``."""
    return f"${{{re.sub(r'[^A-Za-z0-9]+', '_', found[1]).upper().strip('_')}}}"


# -- showing things ------------------------------------------------------


def _show(app: Hallway, name: str, status: dict[str, Any]) -> None:
    """Say what has come with it."""
    facts = status.get("facts", {})
    about = facts.get("server") or status.get("kind", "")
    off = ", but switched off" if status.get("state") == "off" else ""
    print(f"Plugged in: {styled(name, 'bold')}" + (f" ({about}{off})" if about else ""))
    plug = _find(app, name)
    if plug is None:
        return
    tools = [entry for entry in plug.entries() if entry.kind == "tool"]
    wide = max((len(entry.key) for entry in tools), default=0)
    for entry in tools:
        text = entry.definition.get("description", "").strip().split("\n")[0]
        print(_cut(f"  {entry.key:<{wide}}  {text}"))
    others = {kind: names for kind, names in status.get("offers", {}).items() if kind != "tools"}
    if others:
        print(f"  {_counts(others)}")
    for line in _events(status):
        print(f"  {line}")
    left = [each for each in plug.left_out() if each in plug.connector.optional]
    if left:
        print(styled(wrap(f"There is more: hallway plug {name} also={','.join(left)}"), "dim"))


def _events(status: dict[str, Any]) -> list[str]:
    """What it does by itself."""
    facts = status.get("facts", {})
    found = [f"sends {', '.join(status['sends'])}"] if status.get("sends") else []
    return found + [f"{key} {facts[key]}" for key in ("next", "files") if key in facts]


def _list(options: argparse.Namespace, home: Home) -> int:
    from ..background import control

    facts = control.status(home.path)
    if facts is not None and "connectors" in facts:
        found = facts["connectors"]
    else:
        app = _open(options)
        with app:
            found = app.connectors.status()
    if found:
        print("Plugged in:")
        for line in describe(found):
            print(line)
        print()
    print("What can be plugged in:")
    available = kinds.available(home.connectors)
    wide = max(map(len, available))
    for kind, text in available.items():
        print(_cut(f"  {styled(f'{kind:<{wide}}', 'bold')}  {text}"))
    print("\nMore about one of them: hallway plug --about KIND")
    return 1 if any(each["state"] == "failed" for each in found.values()) else 0


def describe(found: dict[str, dict[str, Any]]) -> list[str]:
    """A line for each connector."""
    lines = []
    wide = max(map(len, found), default=0)
    kind_wide = max((len(each["kind"]) for each in found.values()), default=0)
    for name, each in found.items():
        start = f"  {name:<{wide}}  {each['kind']:<{kind_wide}}  "
        if "problem" in each:
            lines.append(styled(start + each["problem"], "red"))
        elif each["state"] == "off":
            lines.append(styled(f"{start}switched off", "dim"))
        else:
            texts = [_counts(each["offers"]), *_events(each), _STATES.get(each["state"], "")]
            lines.append(start + ", ".join(filter(None, texts)))
    return lines


def _counts(offers: dict[str, list[str]]) -> str:
    counts = {kind: len(names) for kind, names in offers.items()}
    counts["resources"] = counts.get("templates", 0) + counts.get("resources", 0)
    return ", ".join(
        f"{counts[kind]} {kind if counts[kind] > 1 else kind[:-1]}"
        for kind in ("tools", "resources", "prompts", "handlers")
        if counts.get(kind)
    )


def _explain(kind: str, home: Home) -> int:
    """Show what can be set."""
    cls, _ = kinds.find(kind, home.connectors)
    schema = settings_of(cls).schema
    text = kinds.available(home.connectors).get(kind) or (cls.__doc__ or "").strip().split("\n")[0]
    print(wrap(f"{kind}: {text}"))
    print("\nSettings, as NAME=VALUE:")
    required = schema.get("required", ())
    for name, each in schema.get("properties", {}).items():
        if "description" in each:
            _print_setting(name, each, is_required=name in required)
    print("\nEvery kind has these as well:")
    for name, each in kinds.COMMON["properties"].items():
        _print_setting(name, each)
    return 0


def _print_setting(name: str, schema: dict[str, Any], *, is_required: bool = False) -> None:
    text = schema["description"]
    default = schema.get("default")
    if is_required:
        text += " (needed)"
    elif isinstance(default, bool):
        text += f" (usually {'on' if default else 'off'})"
    elif default not in (None, "", [], {}):
        text += f" (usually {default})"
    print(f"  {styled(name, 'bold')}")
    print(wrap(text, "      "))


def _cut(line: str) -> str:
    """One line on the screen, unless somebody else reads it."""
    room = width()
    return line if not sys.stdout.isatty() or len(line) <= room else f"{line[: room - 1]}…"


# -- unplug --------------------------------------------------------------


def unplug(options: argparse.Namespace) -> int:
    home, config = open_settings(options)
    for name in options.names:
        if not config.unplug(name):
            known = ", ".join(config["connectors"])
            hint = f" There are: {known}" if known else ""
            raise HallwayError(f"nothing with the name {name} is plugged in.{hint}")
    config.write()
    from ..registry.store import Store

    store = Store(home.registry)
    store.open()
    for name in options.names:
        store.forget(f"connector/{name}")
    store.close()
    print(f"Unplugged: {', '.join(options.names)}")
    return tell_server(home)
