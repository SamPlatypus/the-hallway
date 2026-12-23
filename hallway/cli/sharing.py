"""The options that say what clients may see: ``--read``, ``--write`` and others."""

from __future__ import annotations

import os

from ..errors import ConfigError

TYPE_CHECKING = False
if TYPE_CHECKING:
    import argparse

    from ..app import Hallway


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


def apply(app: Hallway, options: argparse.Namespace) -> None:
    """Share what the options say."""
    for given in options.read:
        name, path = _split(given)
        app.share.folder(path, name)
    for given in options.write:
        name, path = _split(given)
        app.share.folder(path, name, write=True)
    for given in options.database:
        name, path = _split(given)
        app.share.database(path, name)
    for given in options.api:
        name, equals, url = given.partition("=")
        if not equals:
            raise ConfigError(f"--api {given}: write it as NAME=URL")
        app.share.api(name, url)
    if options.phone is not None:
        app.share.phone(*filter(None, options.phone.replace(" ", ",").split(",")))


def _split(given: str) -> tuple[str, str]:
    """Take ``notes=~/Documents/notes`` apart. The name may be missing."""
    name, equals, path = given.partition("=")
    if not equals or "/" in name or os.path.exists(os.path.expanduser(given)):
        return "", given
    return name, path
