"""``hallway llama``: start llama.cpp with a model that can use the tools."""

from __future__ import annotations

import os
import shlex
import signal
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from urllib.parse import urlsplit

from ..chat import llama as server
from ..chat.agent import INTRODUCTION
from ..chat.gguf import ModelFile, find_models, size_of
from ..config import Config
from ..device import facts
from ..device.model import DEFAULT_URL, LocalModel
from ..device.paths import expand_path, shorten
from ..errors import CannotAsk, HallwayError, ToolError
from ..home import Home
from ..server.signals import Bell
from .terminal import styled

TYPE_CHECKING = False
if TYPE_CHECKING:
    import argparse
    from collections.abc import Iterator
    from typing import Any

#: Reading some gigabytes from the storage of an old phone takes that long.
_START_SECONDS = 600.0
_GET_ONE = """\
There is no language model yet. This downloads a small one, Gemma 4 E2B with 3.4 GB:
  llama download -hf ggml-org/gemma-4-E2B-it-GGUF:Q4_0
Any other file that ends with .gguf will do as well, for example in ~/models"""


def llama(options: argparse.Namespace) -> int:
    home = Home(options.home)
    home.create()
    home.read_model_key()
    program = server.find_program()
    model = _choose(options.model, home)
    if model is None:
        return 1
    if options.pictures:
        model.eyes = model.find_eyes()
        if not model.eyes:
            raise HallwayError(
                f"there is no file next to {shorten(model.path)} that lets it see pictures. Such "
                "a file has mmproj in its name. If there is one, this downloads it together with "
                "the model: llama download -hf"
            )
    room = options.context or server.room_for(model)
    url = _address(home, options.port)
    config = Config.read(home.config)
    who = config["chat.system"] or INTRODUCTION
    arguments = server.command(
        program,
        model,
        home,
        port=urlsplit(url).port or 80,
        context=room,
        tools=not options.no_tools,
        thinks=bool(config["model_thinks"]),
        system="\n".join(filter(None, [who, config["instructions"]])),
        known=server.known_options(program),
        more=options.more,
    )
    if options.print:
        print(shlex.join(arguments))
        return 0
    _check_memory(model, room)
    client = LocalModel(url, key_file=home.model_key)
    if _is_there(client):
        raise HallwayError(
            f"there is already a language model at {url}. End it, for example with: "
            "pkill llama-server. Or use another port: --port"
        )
    log = os.path.join(home.llama, "server.log")
    # Whatever ends this program has to end llama-server as well, or it would keep some
    # gigabytes of memory, and nobody would know. SIGHUP comes when somebody closes the
    # terminal. An exception in the middle of the start, or while Python asks about the
    # other process, would get in the way. So signals are noted, and obeyed in between.
    with Bell("SIGINT", "SIGTERM", "SIGHUP", "SIGCHLD") as bell:
        process = _start(arguments, log)
        try:
            about = _wait(process, client, model, log, bell)
            with open(_last(home), "w", encoding="utf-8") as file:
                file.write(model.path + "\n")
            if options.chat:
                with _interrupted_at_once(bell):
                    return _chat(options, url)
            _explain(about, url, home, model, tools="--mcp-servers-config" in arguments)
            raise HallwayError(_why_ended(_wait_for_end(process, bell), log))
        except KeyboardInterrupt:
            return 0
        finally:
            _end(process)


# -- which model ----------------------------------------------------------


def _choose(name: str | None, home: Home) -> ModelFile | None:
    """The model that the user means. None if they have to choose first."""
    if name:
        path = os.path.abspath(expand_path(name))
        if os.path.isfile(path):
            return ModelFile(path)
        found = [each for each in find_models() if name.lower() in os.path.basename(each).lower()]
        if not found:
            raise HallwayError(f"there is no model {name}. Without a name, this shows all")
    else:
        found = find_models()
        try:
            with open(_last(home), encoding="utf-8") as file:
                last = file.read().strip()
        except OSError:
            last = ""
        if os.path.isfile(last):
            return ModelFile(last)
        if not found:
            print(_GET_ONE)
            return None
    if len(found) == 1:
        return ModelFile(found[0])
    print("There are several models:")
    for each in found:
        size = f"{size_of(each) / 1e9:.1f} GB"
        print(f"  {styled(os.path.basename(each), 'bold')}  {styled(size, 'dim')}")
    print(f"Choose one by a part of its name, such as: hallway llama {_only_of(found)}")
    return None


def _only_of(paths: list[str]) -> str:
    """What only the first of these names has: ``E2B`` in ``gemma-4-E2B-it.gguf``."""
    name, *others = (os.path.basename(path) for path in paths)
    words = name[: -len(".gguf")].split("-")
    for count in range(1, len(words) + 1):
        for start in range(len(words) - count + 1):
            part = "-".join(words[start : start + count])
            if len(part) > 1 and not any(part.lower() in other.lower() for other in others):
                return part
    return shlex.quote(paths[0])


def _last(home: Home) -> str:
    """The file with the path of the model that was used the last time."""
    return os.path.join(home.llama, "last")


def _check_memory(model: ModelFile, room: int) -> None:
    if not server.is_too_large(model, room):
        return
    needed, total = server.memory_for(model, room), facts.memory()["total"]
    print(
        styled(
            f"This model needs about {needed / 1e9:.1f} GB of memory, and there are only "
            f"{total / 1e9:.1f} GB. It will be slow, and Android may end it. "
            "A smaller one would be better.",
            "yellow",
            sys.stderr,
        ),
        file=sys.stderr,
    )


# -- starting and ending it -----------------------------------------------


def _address(home: Home, port: int | None) -> str:
    """Where the model will be: where the settings expect it, if that is on this phone."""
    wanted = Config.read(home.config)["model"]
    usual = urlsplit(wanted if isinstance(wanted, str) else DEFAULT_URL)
    is_here = usual.hostname in ("127.0.0.1", "localhost") and usual.scheme == "http"
    return f"http://127.0.0.1:{port or (is_here and usual.port) or 8080}"


def _obey(number: int) -> None:
    """End this program, if that is what a signal is for."""
    if number == signal.SIGINT:
        raise KeyboardInterrupt
    if number in (signal.SIGTERM, signal.SIGHUP):
        raise SystemExit(128 + number)


@contextmanager
def _interrupted_at_once(bell: Bell) -> Iterator[None]:
    """Obey signals whatever the program is doing. A chat needs that for Ctrl+C."""
    while number := bell.wait(0):
        _obey(number)  # it came a moment ago
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    finals = (signal.SIGTERM, signal.SIGHUP)
    is_over = threading.Event()
    main = threading.get_ident()

    def obey(number: int, _frame: object) -> None:
        if number in finals:
            is_over.set()
        _obey(number)

    def insist() -> None:
        # input() does not notice a signal that comes just before it begins to wait.
        # Ctrl+C can be pressed again, but these come only once.
        while not is_over.is_set():
            number = bell.wait()
            while number in finals and not is_over.wait(0.1):
                signal.pthread_kill(main, number)

    before = {each: signal.signal(each, obey) for each in (signal.SIGINT, *finals)}
    helper = threading.Thread(target=insist, name="signals", daemon=True)
    helper.start()
    try:
        yield
    finally:
        is_over.set()
        for each, handler in before.items():
            signal.signal(each, handler)
        bell.ring()
        helper.join()


def _is_there(client: LocalModel) -> bool:
    try:
        client.about(1.0)
    except CannotAsk:
        return False
    except ToolError:
        return True  # it is not ready, or something else
    return True


def _start(arguments: list[str], log: str) -> subprocess.Popen[bytes]:
    with open(log, "wb") as file:
        try:
            return subprocess.Popen(
                arguments,
                stdin=subprocess.DEVNULL,
                stdout=file,
                stderr=file,
                start_new_session=True,  # Ctrl+C is for this program, which ends the other
            )
        except OSError as exc:
            raise HallwayError(f"{arguments[0]} does not start: {exc}") from exc


def _wait(
    process: subprocess.Popen[bytes], client: LocalModel, model: ModelFile, log: str, bell: Bell
) -> dict[str, Any]:
    """Until the model can answer. Returns what it says about itself."""
    started = time.monotonic()
    watched = sys.stderr.isatty()
    try:
        while time.monotonic() - started < _START_SECONDS:
            if watched:
                text = f"  loading {model.name} … {time.monotonic() - started:.0f} s"
                print(f"\r\x1b[K{styled(text, 'dim', sys.stderr)}", end="", file=sys.stderr)
                sys.stderr.flush()
            code = process.poll()
            if code is not None:
                raise HallwayError(_why_ended(code, log))
            try:
                return client.about(2.0)
            except ToolError:
                _obey(bell.wait(0.3))
    finally:
        if watched:
            print("\r\x1b[K", end="", file=sys.stderr, flush=True)
    raise HallwayError(f"llama-server does not get ready. What it says is in {shorten(log)}")


def _wait_for_end(process: subprocess.Popen[bytes], bell: Bell) -> int:
    """Sleep until llama-server has ended, or until a signal ends this program."""
    if threading.current_thread() is not threading.main_thread():
        return process.wait()
    while (code := process.poll()) is None:
        _obey(bell.wait())
    return code


def _why_ended(code: int, log: str) -> str:
    if code == -signal.SIGKILL:
        return (
            "Android has ended llama-server, probably because it needs too much memory. "
            "Close other apps, or use a smaller model or a shorter --context. It is slower, "
            "but needs less memory with: hallway llama -- --no-repack"
        )
    try:
        with open(log, encoding="utf-8", errors="replace") as file:
            lines = [line.rstrip() for line in file if line.strip()]
    except OSError:
        lines = []
    said = "".join(f"\n  {line[:300]}" for line in lines[-8:])
    return f"llama-server has ended (code {code}). The last lines of {shorten(log)}:{said}"


def _end(process: subprocess.Popen[bytes]) -> None:
    if process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(10)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


# -- what next ------------------------------------------------------------


def _chat(options: argparse.Namespace, url: str) -> int:
    from . import main

    words = ["chat", "--model", url]
    for name, value in (("--home", options.home), ("--log", options.log)):
        words += [name, value] if value else []
    return main(words)


def _explain(about: dict[str, Any], url: str, home: Home, model: ModelFile, *, tools: bool) -> None:
    room = f", with room for {about['context']} tokens" if about.get("context") else ""
    print(f"{styled(model.name, 'bold')} is ready{room}.")
    print("  In a terminal:  hallway chat")
    if about.get("images"):
        print('                  hallway chat "What is on @photo.jpg?"')
    print(f"  In a browser:   {url}")
    if tools:
        print(f"                  It asks for this key once: {home.read_model_key()}")
    if not about.get("tools") and tools:
        print(
            styled(
                "Its template knows nothing about tools, so only hallway chat can use them.",
                "yellow",
            )
        )
    print(styled("Ctrl+C ends it.", "dim"), flush=True)
