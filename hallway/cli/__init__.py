"""The ``hallway`` command."""

from __future__ import annotations

import itertools
import sys

from .. import __version__, log
from ..errors import HallwayError

TYPE_CHECKING = False
if TYPE_CHECKING:
    import argparse
    from collections.abc import Sequence
    from typing import Any


def main(arguments: Sequence[str] | None = None) -> int:
    parser = _parser()
    options = parser.parse_args(_with_values(sys.argv[1:] if arguments is None else arguments))
    if options.log:
        log.configure(options.log)
    try:
        code: int = options.run(options)
        sys.stdout.flush()
        return code
    except HallwayError as exc:
        print(f"hallway: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print(file=sys.stderr)
        return 130
    except BrokenPipeError:  # such as: hallway tools | head
        _discard_output()
        return 141


def _with_values(arguments: Sequence[str]) -> list[str]:
    """Give some options a value only if what follows them can be one.

    ``hallway prompt --model plan`` is about the prompt ``plan`` and the usual
    address of the model, but argparse would take ``plan`` for the address.
    """
    found = list(arguments)
    for index, (word, following) in enumerate(itertools.pairwise(found)):
        if word == "--":
            break
        if word == "--model":
            is_value = following == "localhost" or any(sign in following for sign in ":/.")
        elif word == "--phone":
            from difflib import get_close_matches

            from ..resources.phone import PRIVATE

            is_list = "," in following or " " in following
            is_value = is_list or bool(get_close_matches(following, PRIVATE, cutoff=0.8))
        else:
            continue
        if not is_value:
            found[index] = f"{word}="
    return found


def _discard_output() -> None:
    """Python flushes its streams when it ends, and would report the same error."""
    import os

    try:
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
    except (OSError, ValueError):
        pass


def _parser() -> argparse.ArgumentParser:
    import argparse

    from . import sharing

    parser = argparse.ArgumentParser(
        prog="hallway", description="Local tools for the language model on your phone."
    )
    parser.add_argument("--version", action="version", version=f"hallway {__version__}")
    commands = parser.add_subparsers(title="commands", metavar="COMMAND", required=True)

    def command(name: str, run: str, text: str, *, shares: bool = False, asks: bool = False) -> Any:
        found = commands.add_parser(name, help=text, description=text)
        found.set_defaults(run=_lazy(run))
        found.add_argument(
            "--home", metavar="DIR", help="where plugins and settings are (default: ~/.hallway)"
        )
        found.add_argument("--log", choices=list(log.LEVELS), help="how much to report on stderr")
        if asks:
            found.add_argument(
                "--model",
                metavar="URL",
                nargs="?",
                const="",
                help="a language model that answers the steps of prompts and what tools ask "
                "(without a URL: http://127.0.0.1:8080)",
            )
        if shares:
            sharing.add_options(found)
        return found

    serve = command("serve", "serve:serve", "Run the server.", shares=True, asks=True)
    serve.add_argument(
        "--stdio", action="store_true", help="talk to the program that started it (default)"
    )
    serve.add_argument(
        "--http", metavar="PORT", type=int, nargs="?", const=8765, help="accept HTTP on this phone"
    )
    serve.add_argument(
        "--socket", metavar="PATH", nargs="?", const="", help="accept clients at a Unix socket"
    )
    serve.add_argument(
        "--no-token", action="store_true", help="let every app on the phone use the HTTP port"
    )
    serve.add_argument(
        "--plugins", metavar="DIR", action="append", default=[], help="another folder with plugins"
    )
    serve.add_argument(
        "--prompts", metavar="DIR", action="append", default=[], help="another folder with prompts"
    )
    serve.add_argument(
        "--no-builtin", action="store_true", help="do not offer the tools now and calculate"
    )

    new = command("new", "develop:new", "Start a plugin or a prompt from a template.")
    new.add_argument("name", nargs="?", help="what it is called, such as read_note")
    new.add_argument("--template", "-t", default="basic", help="which one (without a name: a list)")
    new.add_argument("--test", action="store_true", help="also write a test")

    check = command(
        "check",
        "check:check",
        "Load plugins and prompts, and point out what could be better.",
        shares=True,
    )
    check.add_argument("names", nargs="*", metavar="NAME", help="names or files (default: all)")

    call = command(
        "call", "develop:call", "Use a tool, the way a language model does.", shares=True, asks=True
    )
    call.add_argument("tool")
    call.add_argument("arguments", nargs="*", metavar="NAME=VALUE")
    call.add_argument("--json", metavar="OBJECT", help="all arguments as a JSON object")
    call.add_argument("--raw", action="store_true", help="show the whole result as JSON")

    tools = command("tools", "develop:tools", "List all tools.", shares=True)
    tools.add_argument("--json", action="store_true", help="show the complete definitions")

    resources = command("resources", "read:resources", "List what clients can read.", shares=True)
    resources.add_argument("search", nargs="?", default="", help="show only what contains this")
    resources.add_argument("--json", action="store_true", help="show the complete definitions")

    read = command("read", "read:read", "Read a resource, the way an app does.", shares=True)
    read.add_argument("uri", help="its address, such as notes://today, or the path of a file")
    read.add_argument("--raw", action="store_true", help="show the whole result as JSON")

    prompts = command("prompts", "prompts:prompts", "List all prompts.", shares=True)
    prompts.add_argument("--json", action="store_true", help="show the complete definitions")

    prompt = command(
        "prompt", "prompts:prompt", "Fill in a prompt, the way an app does.", shares=True, asks=True
    )
    prompt.add_argument("prompt", metavar="NAME")
    prompt.add_argument("arguments", nargs="*", metavar="NAME=VALUE")
    prompt.add_argument(
        "--run", dest="answered", action="store_true", help="let the language model answer it"
    )
    prompt.add_argument("--raw", action="store_true", help="show the whole result as JSON")

    enable = command("enable", "develop:enable", "Offer something again.")
    disable = command("disable", "develop:disable", "Hide something from clients.")
    for switch in (enable, disable):
        switch.add_argument("name", help="a tool, a prompt, or the address of a resource")
    return parser


def _lazy(target: str) -> Any:
    """Import what a command needs when it runs."""
    module, _, name = target.partition(":")

    def run(options: argparse.Namespace) -> int:
        from importlib import import_module

        code: int = getattr(import_module(f"{__name__}.{module}"), name)(options)
        return code

    return run
