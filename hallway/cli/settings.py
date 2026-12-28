"""``hallway share``, ``unshare``, ``config``, ``secret`` and ``token``"""

from __future__ import annotations

import json
import os
import sys

from ..config import Config, describe, keys, read_variables, write_variables
from ..device.paths import is_place, shorten
from ..errors import ConfigError, HallwayError
from ..home import Home
from . import sharing
from .terminal import styled, tell_server, wrap

TYPE_CHECKING = False
if TYPE_CHECKING:
    import argparse
    from typing import Any

_WHAT = {"folder": "", "database": "database", "api": "web service", "phone": ""}


def open_settings(options: argparse.Namespace) -> tuple[Home, Config]:
    home = Home(options.home)
    home.create()
    return home, Config.read(home.config)


# -- share, unshare ------------------------------------------------------


def share(options: argparse.Namespace) -> int:
    home, config = open_settings(options)
    for given in options.paths:
        _, path = sharing.split(given)
        if path.lower().startswith(("http://", "https://")):
            options.api.append(given)
        elif given == "phone" and not os.path.exists(given):
            options.phone = options.phone or ""
        elif _is_database(path):
            options.database.append(given)
        else:
            options.read.append(given)
    options.paths = []
    added = [(kind, _lasting(kind, details)) for kind, details in sharing.shares(options)]
    if not added:
        return _list(options)
    before = [_where(details) for _, details in config.shares()]
    for kind, details in added:
        other = "" if details.get("name") else config.namesake(kind, details)
        if other:
            raise HallwayError(
                f"{other} has the same name. Choose another one: "
                f"hallway share NAME={details['path']}"
            )
        config.add(kind, details)
    new = [details["path"] for kind, details in added if kind == "folder" and _is_missing(details)]
    app = sharing.build(options, added)
    assert app.manifest is not None
    config.write()  # it works, so it can be saved
    for kind, details in added:
        shared = app.manifest.find(kind, details)
        assert shared is not None
        print(f"Shared: {_line(shared, is_new=details.get('path') in new)}")
    left = [_where(details) for _, details in config.shares()]
    gone = [where for where in before if where not in left]
    if gone:
        print(f"Not shared any more: {', '.join(gone)}")
    return tell_server(home)


def _where(details: dict[str, Any]) -> str:
    return str(details.get("path") or details.get("url", ""))


def _is_missing(folder: dict[str, Any]) -> bool:
    """A folder that may be changed is created if there is none."""
    from ..device.paths import expand_path

    try:
        return not os.path.exists(expand_path(folder["path"]))
    except HallwayError:
        return False  # this is explained later


def _is_database(path: str) -> bool:
    from ..device.paths import expand_path

    try:
        with open(expand_path(path), "rb") as file:
            return file.read(15) == b"SQLite format 3"
    except (OSError, HallwayError):
        return False  # whatever is wrong with it is explained later


def _lasting(kind: str, details: dict[str, Any]) -> dict[str, Any]:
    """Make a path independent of the folder in which the command runs."""
    path = details.get("path", "")
    if path and not is_place(path) and not path.startswith("~"):
        from ..device.paths import expand_path

        details = {**details, "path": shorten(os.path.abspath(expand_path(path)))}
    return details


def _list(options: argparse.Namespace) -> int:
    app = sharing.build(options)
    assert app.manifest is not None
    shared = app.manifest.shared()
    for each in shared:
        print(_line(each))
    if not shared:
        print("Nothing is shared yet. Try: hallway share documents:")
    return 1 if any(each.problem for each in shared) else 0


def _line(shared: Any, *, is_new: bool = False) -> str:
    options = shared.options
    if shared.problem:
        return styled(shared.problem, "red")
    if shared.kind == "phone":
        more = ", ".join(options["private"])
        where = f"battery, memory, storage{', ' if more else ''}{more}"
    else:
        where = _where(options)
    notes = [
        _WHAT[shared.kind],
        "a new folder" if is_new else "",
        "may be changed" if options.get("write") else "",
    ]
    note = ", ".join(filter(None, notes))
    line = f"{styled(shared.name, 'bold')}  {where}"
    return line + (styled(f"  ({note})", "dim") if note else "")


def unshare(options: argparse.Namespace) -> int:
    home, config = open_settings(options)
    for name in options.names:
        if not config.remove(name):
            known = [each.name or each.options.get("path", "") for each in _shared(options)]
            hint = f" Shared are: {', '.join(known)}" if known else ""
            raise HallwayError(f"nothing with the name {name} is shared.{hint}")
    config.write()
    print(f"Not shared any more: {', '.join(options.names)}")
    return tell_server(home)


def _shared(options: argparse.Namespace) -> list[Any]:
    app = sharing.build(options)
    assert app.manifest is not None
    return app.manifest.shared()


# -- config --------------------------------------------------------------


def config(options: argparse.Namespace) -> int:
    home, settings = open_settings(options)
    key, value = options.key, options.value
    if key is None:
        return _show_all(home, settings)
    if options.unset:
        if value is not None:
            raise HallwayError("--unset needs only the name of the setting")
        settings.reset(key)
    elif value is None:
        return _show(settings, key)
    else:
        settings.set(key, value)
    settings.write()
    print(f"{key} = {_as_text(settings[key])}")
    return tell_server(home)


def _show_all(home: Home, settings: Config) -> int:
    names = list(keys())
    wide = max(map(len, names)) + 2
    for name in names:
        line = f"{name:<{wide}}{_as_text(settings[name])}".rstrip()
        print(line if settings.is_set(name) else styled(line, "dim"))
    for name in settings.unknown:
        print(styled(f"{name} is unknown", "yellow"))
    print(f"\nThey are in {shorten(home.config)}. Explain one: hallway config NAME")
    return 0


def _show(settings: Config, key: str) -> int:
    schema = describe(key)
    print(_as_text(settings[key]))
    if sys.stdout.isatty():
        text = schema["description"]
        choices = schema.get("enum")
        if choices:
            text += f": {', '.join(choices)}"
        if settings.is_set(key) and "default" in schema:
            text += f". Usually {_as_text(schema['default'])}"
        print(styled(wrap(text), "dim"))
    return 0


def _as_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "on" if value else "off"
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


# -- secret, token -------------------------------------------------------


def secret(options: argparse.Namespace) -> int:
    home = Home(options.home)
    home.create()
    variables = read_variables(home.variables)
    name = options.name
    if name is None:
        for known in variables:
            print(known)
        if not variables:
            print("There are none yet. Add one with: hallway secret NAME")
        return 0
    if options.value is not None:
        raise HallwayError(
            f"the shell remembers what you type here. Run this, and it will ask: "
            f"hallway secret {name.partition('=')[0]}"
        )
    if not (name.isidentifier() and name.isascii()):
        raise ConfigError(f"{name!r} cannot be the name of a variable. Such as: LAMP_TOKEN")
    if options.unset:
        if variables.pop(name, None) is None:
            raise HallwayError(f"there is no variable {name}")
    else:
        variables[name] = _ask_secretly(name)
    write_variables(home.variables, variables)
    print(f"{name} is {'forgotten' if options.unset else 'saved'}.")
    return tell_server(home)


def _ask_secretly(name: str) -> str:
    if sys.stdin.isatty():
        from getpass import getpass

        value = getpass(f"{name}: ")
    else:
        value = sys.stdin.readline()
    value = value.strip()
    if not value:
        raise HallwayError("nothing was saved")
    return value


def token(options: argparse.Namespace) -> int:
    home = Home(options.home)
    if options.new and os.path.exists(home.token):
        os.unlink(home.token)
    print(home.read_token())
    return tell_server(home, quiet=True) if options.new else 0
