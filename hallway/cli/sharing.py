"""The options that say what clients may see: ``--read``, ``--write`` and others."""

from __future__ import annotations

import os

from ..errors import ConfigError

TYPE_CHECKING = False
if TYPE_CHECKING:
    import argparse
    from collections.abc import Iterator, Sequence
    from typing import Any

    from ..app import Hallway
    from ..config import Config


def add_options(parser: argparse.ArgumentParser) -> None:
    group = parser.add_argument_group("what clients may see")
    group.add_argument(
        "--read",
        metavar="[NAME=]DIR",
        action="append",
        default=[],
        help="let clients read the files in a folder",
    )
    group.add_argument(
        "--write",
        metavar="[NAME=]DIR",
        action="append",
        default=[],
        help="let clients read and write the files in a folder",
    )
    group.add_argument(
        "--database",
        metavar="[NAME=]FILE",
        action="append",
        default=[],
        help="let clients query an SQLite database",
    )
    group.add_argument(
        "--api",
        metavar="NAME=URL",
        action="append",
        default=[],
        help="let clients ask a web service on this phone or in the local network",
    )
    group.add_argument(
        "--phone",
        metavar="MORE",
        nargs="?",
        const="",
        help="tell clients about battery, memory and storage; MORE is a list such as "
        "clipboard,location,contacts",
    )


def shares(options: argparse.Namespace) -> Iterator[tuple[str, dict[str, Any]]]:
    """What the options say, as pairs of a kind and its details."""
    for given in options.read:
        name, path = split(given)
        yield "folder", {"path": path, "name": name}
    for given in options.write:
        name, path = split(given)
        yield "folder", {"path": path, "name": name, "write": True}
    for given in options.database:
        name, path = split(given)
        yield "database", {"path": path, "name": name}
    for given in options.api:
        name, url = split(given)
        if not name:
            raise ConfigError(f"{given} needs a name. Write it as NAME=URL")
        yield "api", {"name": name, "url": url}
    if options.phone is not None:
        yield "phone", {"private": [*filter(None, options.phone.replace(" ", ",").split(","))]}


def build(
    options: argparse.Namespace,
    given: Sequence[tuple[str, dict[str, Any]]] | None = None,
    /,
    *,
    connectors: dict[str, dict[str, Any]] | None = None,
    **more: Any,
) -> Hallway:
    """The server that the configuration and the options describe.

    What the options say has to work. What the file says need not at the moment,
    because it may be on a memory card that is not there. ``given`` is what to
    share in addition, if it is not what the options say, and ``connectors`` what
    to plug in.
    """
    from ..app import Hallway

    if given is None:
        given = list(shares(options)) if hasattr(options, "read") else []

    def adjust(config: Config) -> None:
        for kind, details in given:
            config.add(kind, details)
        for name, settings in (connectors or {}).items():
            config.plug(name, settings)
        if getattr(options, "model", None) is not None:
            config.set("model", options.model or "on")
        for key in ("plugins", "prompts"):
            paths = getattr(options, key, None)
            if isinstance(paths, list) and paths:
                config.set(key, [*config[key], *paths])

    app = Hallway.from_home(options.home, adjust=adjust, **more)
    assert app.manifest is not None
    for each in given:
        shared = app.manifest.find(*each)
        if shared is not None and shared.problem:
            raise ConfigError(shared.problem)
    if getattr(options, "model", None) is not None and "model" in app.manifest.problems:
        raise ConfigError(app.manifest.problems["model"])
    return app


def split(given: str) -> tuple[str, str]:
    """Take ``notes=~/Documents/notes`` apart. The name may be missing."""
    name, equals, path = given.partition("=")
    if not equals or "/" in name or os.path.exists(os.path.expanduser(given)):
        return "", given
    return name, path
