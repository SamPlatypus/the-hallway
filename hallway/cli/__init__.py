"""The ``hallway`` command."""

from __future__ import annotations

import itertools
import sys

from .. import __version__, log
from ..errors import HallwayError

TYPE_CHECKING = False
if TYPE_CHECKING:
    import argparse
    from collections.abc import Iterable, Sequence
    from typing import Any


def main(arguments: Sequence[str] | None = None) -> int:
    given = list(sys.argv[1:] if arguments is None else arguments)
    try:
        # Every client starts one of these, so it should be small. It does
        # without the module that understands arguments.
        if given == ["connect"] or (len(given) == 3 and given[:2] == ["connect", "--home"]):
            from .background import connect_to

            return connect_to(given[2] if len(given) == 3 else None)
        # Whatever comes behind -- is for another program.
        has_more = given[:1] in (["llama"], ["plug"]) and "--" in given
        cut = given.index("--") if has_more else len(given)
        parser, commands = _parser()
        _check_command(parser, commands, given)
        options, rest = parser.parse_known_args(_with_values(given[:cut]))
        # The module argparse gives up when words go on after an option.
        if rest and (not options.rest or any(word.startswith("-") for word in rest)):
            parser.error(f"unrecognized arguments: {' '.join(rest)}")
        if rest:
            setattr(options, options.rest, [*getattr(options, options.rest), *rest])
        options.more = given[cut + 1 :]
        if options.log:
            log.configure(options.log)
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


def _check_command(
    parser: argparse.ArgumentParser, commands: Iterable[str], given: list[str]
) -> None:
    """Say briefly what is wrong. The module argparse would list all commands in one line."""
    if not given:
        parser.print_help()
        parser.exit(2)
    if not given[0].startswith("-") and given[0] not in commands:
        from difflib import get_close_matches

        similar = get_close_matches(given[0], commands, 1)
        hint = f"Did you mean {similar[0]}?" if similar else "This shows all: hallway --help"
        parser.exit(2, f"hallway: there is no command {given[0]}. {hint}\n")


def _with_values(arguments: list[str]) -> list[str]:
    """Give some options a value only if what follows them can be one.

    ``hallway prompt --model plan`` is about the prompt ``plan`` and the usual
    address of the model, but argparse would take ``plan`` for the address.
    """
    found = list(arguments)
    for index, (word, following) in enumerate(itertools.pairwise(arguments)):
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


def _parser() -> tuple[argparse.ArgumentParser, Iterable[str]]:
    """What understands the arguments, and the names of all commands."""
    import argparse

    from . import sharing

    parser = argparse.ArgumentParser(
        prog="hallway", description="Local tools for the language model on your phone."
    )
    parser.add_argument("--version", action="version", version=f"hallway {__version__}")
    commands = parser.add_subparsers(title="commands", metavar="COMMAND", required=True)

    def command(name: str, run: str, text: str, *, shares: bool = False, asks: bool = False) -> Any:
        found = commands.add_parser(name, help=text, description=text)
        found.set_defaults(run=_lazy(run), rest="")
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

    def several(found: Any, name: str, **options: Any) -> None:
        """Any number of words. They may also follow after an option."""
        found.add_argument(name, nargs="*", **options)
        found.set_defaults(rest=name)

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

    start = command("start", "background:start", "Run a server in the background.")
    start.add_argument(
        "--foreground", action="store_true", help="stay here, for a service manager such as runit"
    )
    command("stop", "background:stop", "Stop the server in the background.")
    command("restart", "background:restart", "Start the server in the background again.")
    status = command("status", "background:status", "Show how the server in the background is.")
    status.add_argument("--json", action="store_true", help="show everything it says")
    doctor = command("doctor", "doctor:doctor", "Look for what keeps the server from working well.")
    doctor.add_argument("--json", action="store_true", help="show the findings as JSON")
    logs = command("logs", "background:logs", "Show what the server in the background reports.")
    logs.add_argument("--follow", "-f", action="store_true", help="wait for more")
    logs.add_argument(
        "--lines", "-n", metavar="N", type=int, default=30, help="how many (default: 30)"
    )
    command(
        "connect",
        "background:connect",
        "Be the server for a program on stdio, by asking the one in the background.",
    )
    autostart = command(
        "autostart", "background:autostart", "Start the server together with the phone."
    )
    autostart.add_argument("switch", nargs="?", choices=["on", "off"])
    autostart.add_argument(
        "--every",
        metavar="MINUTES",
        type=int,
        help="also look that often whether Android has ended it (at least 15)",
    )

    new = command("new", "develop:new", "Start a plugin, a prompt or a connector from a template.")
    new.add_argument("name", nargs="?", help="what it is called, such as read_note")
    new.add_argument("--template", "-t", default="basic", help="which one (without a name: a list)")
    new.add_argument("--test", action="store_true", help="also write a test")

    check = command(
        "check",
        "check:check",
        "Load plugins, prompts and connectors, and point out what could be better.",
        shares=True,
    )
    several(check, "names", metavar="NAME", help="names or files (default: all)")

    call = command(
        "call", "develop:call", "Use a tool, the way a language model does.", shares=True, asks=True
    )
    call.add_argument("tool")
    several(call, "arguments", metavar="NAME=VALUE")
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
    several(prompt, "arguments", metavar="NAME=VALUE")
    prompt.add_argument(
        "--run", dest="answered", action="store_true", help="let the language model answer it"
    )
    prompt.add_argument("--raw", action="store_true", help="show the whole result as JSON")

    chat = command(
        "chat", "chat:chat", "Talk with the language model, which uses the tools.", shares=True
    )
    several(
        chat,
        "question",
        help="answer only this (default: a conversation). With a - at the end, it waits for "
        "what another program writes",
    )
    chat.add_argument(
        "--model",
        metavar="URL",
        nargs="?",
        const="",
        help="where the language model is (default: http://127.0.0.1:8080)",
    )
    chat.add_argument("--system", metavar="TEXT", help="who the model is")
    chat.add_argument("--only", metavar="TOOL,TOOL", help="which tools it may use")
    chat.add_argument(
        "--voice", action="store_true", help="speak and listen, with the app Termux:API"
    )
    chat.add_argument("--once", action="store_true", help="with --voice: end after one question")

    llama = command("llama", "llama:llama", "Start llama.cpp with a model that can use the tools.")
    llama.add_argument(
        "model", nargs="?", help="a .gguf file, or a part of its name (default: the last one)"
    )
    llama.add_argument("--chat", action="store_true", help="talk with it here, and end it then")
    llama.add_argument(
        "--pictures", action="store_true", help="let it see pictures, for up to 1 GB more memory"
    )
    llama.add_argument(
        "--port", metavar="PORT", type=int, help="where it can be reached (default: 8080)"
    )
    llama.add_argument(
        "--context", metavar="TOKENS", type=int, help="how much it can remember (default: 8192)"
    )
    llama.add_argument(
        "--no-tools", action="store_true", help="no tools and no key for its page in the browser"
    )
    llama.add_argument(
        "--print", action="store_true", help="only show how llama-server would be started"
    )
    llama.usage = "hallway llama [MODEL] [options] [-- more options for llama-server]"

    emit = command("emit", "events:emit", "Tell plugins and apps that something has happened.")
    emit.add_argument("event", metavar="EVENT", help="what has happened, such as door.open")
    several(emit, "data", metavar="NAME=VALUE", help="facts about it")
    emit.add_argument("--json", metavar="OBJECT", help="the facts as a JSON object")
    emit.add_argument("--source", metavar="NAME", default="shell", help="who says so")
    emit.add_argument(
        "--no-wait",
        action="store_true",
        help="if no server is running: leave it to the next one instead of doing it here",
    )

    events = command("events", "events:events", "Show what has happened.")
    several(events, "names", metavar="EVENT", help="only these, such as lamp.*")
    events.add_argument("--follow", "-f", action="store_true", help="wait for more")
    events.add_argument(
        "--limit", "-n", metavar="N", type=int, default=20, help="how many (default: 20)"
    )
    events.add_argument("--json", action="store_true", help="show each as a line of JSON")
    events.add_argument(
        "--handlers", action="store_true", help="show the functions that wait for events"
    )

    share = command(
        "share", "settings:share", "Share a folder, a database or more, for good.", shares=True
    )
    several(
        share,
        "paths",
        metavar="[NAME=]PATH",
        help="a folder that clients may read, a database, NAME=URL of a web service, or phone "
        "(without any: a list)",
    )
    unshare = command("unshare", "settings:unshare", "Do not share something any more.")
    unshare.add_argument("names", nargs="+", metavar="NAME")

    plug = command(
        "plug",
        "plug:plug",
        "Plug in another MCP server, a program, a web service, the phone or a clock.",
    )
    plug.add_argument("name", nargs="?", metavar="NAME", help="what to call it (without: a list)")
    several(
        plug,
        "settings",
        metavar="NAME=VALUE",
        help="settings, or an address, or the kind of connector if the name does not say it",
    )
    plug.add_argument("--about", metavar="KIND", help="show the settings of a kind")
    plug.add_argument(
        "--json",
        metavar="TEXT",
        nargs="?",
        const="-",
        help="take over what is meant for the settings of another program: mcpServers",
    )
    plug.add_argument("--anyway", action="store_true", help="also if it does not work right now")
    plug.usage = "hallway plug [NAME] [ADDRESS | KIND] [NAME=VALUE ...] [-- COMMAND ...]"
    unplug = command("unplug", "plug:unplug", "Unplug something.")
    unplug.add_argument("names", nargs="+", metavar="NAME")

    config = command("config", "settings:config", "Show or change the settings.")
    config.add_argument("key", nargs="?", metavar="NAME", help="such as limits.timeout")
    config.add_argument("value", nargs="?", metavar="VALUE", help="what it should be")
    config.add_argument("--unset", action="store_true", help="go back to the usual value")

    secret = command(
        "secret", "settings:secret", "Save a password for plugins and settings, by its name."
    )
    secret.add_argument("name", nargs="?", metavar="NAME", help="such as LAMP_TOKEN")
    secret.add_argument("value", nargs="?", help=argparse.SUPPRESS)  # to explain why not
    secret.add_argument("--unset", action="store_true", help="forget it")

    token = command("token", "settings:token", "Show the password for HTTP clients.")
    token.add_argument("--new", action="store_true", help="invent another one")

    enable = command("enable", "develop:enable", "Offer something again.")
    disable = command("disable", "develop:disable", "Hide something from clients.")
    for switch in (enable, disable):
        switch.add_argument(
            "name", help="a tool, a prompt, a handler, or the address of a resource"
        )
    return parser, commands.choices


def _lazy(target: str) -> Any:
    """Import what a command needs when it runs."""
    module, _, name = target.partition(":")

    def run(options: argparse.Namespace) -> int:
        from importlib import import_module

        code: int = getattr(import_module(f"{__name__}.{module}"), name)(options)
        return code

    return run
