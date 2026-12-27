"""``hallway chat``: the language model of the phone, with all the tools.

The terminal belongs to the main thread. The model and the tools work on
another one, and hand over what they want to show or to ask. This way Ctrl+C
always stops the answer, and nobody else reads what the user types.
"""

from __future__ import annotations

import contextlib
import os
import queue
import shlex
import sys
import threading
import time

from ..chat.agent import (
    CALL,
    END,
    NOT_WANTED,
    PROGRESS,
    READING,
    RESULT,
    TEXT,
    THOUGHT,
    Agent,
    Step,
)
from ..chat.approval import ALWAYS, NO, YES, Approval, ChatSettings
from ..chat.attach import attach, names
from ..chat.kept import Kept
from ..errors import HallwayError, RequestCancelled, RpcError, ToolError, TransportError
from ..home import Home
from ..kit.reply import text_of
from ..server.cancel import CancelToken
from . import sharing
from .flow import Flow
from .terminal import _read, answer_form, answer_url, styled, width

TYPE_CHECKING = False
if TYPE_CHECKING:
    import argparse
    from collections.abc import Callable, Iterator
    from typing import Any

    from ..chat.form import Call
    from ..client import Client
    from ..device.model import LocalModel
    from ..device.voice import Speaker

_HELP = """\
Ask anything. The model uses the tools when it needs them.

  @notes/todo.md   puts a file into the question. The Tab key completes the name
  /tools           what the model can use
  /files TEXT      which files there are, or only those with this in their name
  /clear           forget what was said, and begin a new conversation
  /think           let it think before it answers, which takes longer (again: stop)
  /voice           speak instead of typing, and hear the answers (again: stop)
  /exit            or Ctrl+D
  Ctrl+C           stops an answer"""
#: Reading takes a moment. Only if it takes longer, the user wants to know.
_PATIENCE = 0.7
#: How long another program may take before it writes something. Those of Termux:API
#: need a second or two.
_PIPE_SECONDS = 3.0


def chat(options: argparse.Namespace) -> int:
    question, piped = _question(options.question, options.voice)
    dialog = _Dialog()
    home = Home(options.home)
    home.create()
    settings = ChatSettings(home)
    model = _model(options, home)
    model.about()  # nothing works without it, so say so before anything else
    calls = {
        "on_elicit": dialog.asks(answer_form),
        "on_url": dialog.asks(answer_url),
        "on_sample": model.generate,
    }
    with _connected(options, home, calls) as client:
        may_ask = sys.stdin is not None and sys.stdin.isatty()
        agent = Agent(
            model,
            client,
            system=options.system or settings.system,
            only=options.only.replace(" ", ",").split(",") if options.only else None,
            confirm=Approval(settings, ask=dialog.asks(_may_it) if may_ask else None),
            kept=Kept(model, home.llama),
        )
        talk = _Talk(agent, dialog, home, voice=options.voice)
        if question or piped or options.once:
            return talk.once(question, piped)
        if not may_ask:
            raise HallwayError("there is no question; use: hallway chat QUESTION")
        talk.loop()
        return 0


def _question(words: list[str], voice: bool) -> tuple[str, str]:
    """What the user asks, and what another program writes: ``cat x | hallway chat Why?``

    Termux starts a script from a button on the home screen with an input that stays
    open, although nobody ever writes anything. So this does not wait long, unless there
    is no question, or a ``-`` at its end.
    """
    must_wait = words[-1:] == ["-"]
    question = " ".join(words[:-1] if must_wait else words)
    if sys.stdin is None or sys.stdin.isatty() or (voice and not must_wait):
        return question, ""
    if question and not must_wait and not _has_input(_PIPE_SECONDS):
        print(
            f"There was no input for {_PIPE_SECONDS:.0f} seconds, so this goes on without it. "
            "To wait longer, write a - after the question.",
            file=sys.stderr,
        )
        return question, ""
    return question, sys.stdin.read()


def _has_input(seconds: float) -> bool:
    """Whether there is something to read, or nobody who could still write."""
    import select

    try:
        return bool(select.select([sys.stdin], [], [], seconds)[0])
    except (OSError, ValueError):
        return True  # it is not a file, so it has no reason to wait


def _model(options: argparse.Namespace, home: Home) -> LocalModel:
    from ..config import Config
    from ..manifest import model_of

    config = Config.read(home.config)
    if options.model:
        config.set("model", options.model)  # only here, it is not written
    return model_of(config, home)


@contextlib.contextmanager
def _connected(options: argparse.Namespace, home: Home, calls: dict[str, Any]) -> Iterator[Client]:
    """A client of the server in the background, or else of one just for this."""
    if not any(True for _ in sharing.shares(options)):
        from ..background import control

        client = control.client(home.path, **calls)
        try:
            client.connect()
        except TransportError:
            pass  # there is none
        else:
            try:
                yield client
            finally:
                client.close()
            return
    from .develop import open_app

    app = open_app(options)
    app.events.is_passive = app.connectors.is_passive = False  # this is the server now
    with app, app.client(**calls) as client:
        yield client


def _may_it(call: Call) -> str:
    if not sys.stderr.isatty() or not _fits(_called(call)):
        # The line above does not show all of it, and this is the time to know.
        print(styled(str(call), "bold", sys.stderr), file=sys.stderr)
    choices = {"y": YES, "yes": YES, "n": NO, "no": NO, "a": ALWAYS, "always": ALWAYS}
    try:
        while True:
            answer = choices.get(_read("May I do this? [y]es, [n]o, [a]lways: ").lower())
            if answer is not None:
                return answer
    except (EOFError, KeyboardInterrupt):
        print(file=sys.stderr)
        return NO


def _called(call: Call | None) -> str:
    return f"→ {call}"


def _fits(line: str) -> bool:
    """Whether a line of the terminal has room for it."""
    return len(line) < width()


class _Dialog:
    """What happens on the main thread while others work."""

    def __init__(self) -> None:
        self._events: queue.SimpleQueue[Any] = queue.SimpleQueue()

    def asks(self, function: Callable[..., Any]) -> Callable[..., Any]:
        """Lets other threads call a function that needs the terminal."""

        def ask(*arguments: Any) -> Any:
            if threading.current_thread() is threading.main_thread():
                return function(*arguments)
            answer: queue.SimpleQueue[Any] = queue.SimpleQueue()
            self._events.put(lambda: answer.put(function(*arguments)))
            return answer.get()

        return ask

    def tell(self, step: Step) -> None:
        """Show something, from any thread."""
        self._events.put(step)

    def follow(
        self, work: Callable[[CancelToken], Iterator[Step]], show: Callable[[Step], object]
    ) -> None:
        """Do the work on another thread and show its steps on this one.

        Raises what the work raises, and KeyboardInterrupt if the user has
        stopped it.
        """
        cancel = CancelToken()
        done = object()

        def run() -> None:
            try:
                for step in work(cancel):
                    self._events.put(step)
                self._events.put(done)
            except BaseException as exc:
                self._events.put(exc)

        threading.Thread(target=run, name="answer", daemon=True).start()
        while True:
            event: Any = None
            try:
                event = self._events.get()
                if event is done:
                    break
                if isinstance(event, BaseException):
                    if cancel.cancelled:
                        raise KeyboardInterrupt
                    raise event
                if isinstance(event, Step):
                    if not cancel.cancelled:
                        show(event)
                else:
                    event()  # somebody asks the user
            except KeyboardInterrupt:
                if cancel.cancelled and not isinstance(event, Step):
                    raise
                cancel.cancel("the user has pressed Ctrl+C")


class _Display:
    """Shows the steps on the way to an answer."""

    def __init__(self) -> None:
        is_terminal = sys.stdout.isatty()
        columns = width() if is_terminal else None
        self._flow = Flow(sys.stdout, columns, styles=not os.environ.get("NO_COLOR"))
        #: Whether somebody watches, or the answer goes into a file or a program.
        self._is_watched = sys.stderr.isatty()
        self._has_status = False
        self._begun = time.monotonic()
        self._thoughts = ""
        self.text = ""
        self.reason = ""

    def show(self, step: Step) -> None:
        if step.kind == TEXT:
            self._clear()
            self.text += step.text
            self._flow.write(step.text)
        elif step.kind == END:
            self.reason = step.text
        elif not self._is_watched:
            return
        elif step.kind == READING:
            if time.monotonic() - self._begun > _PATIENCE and step.total:
                self._status(f"reading {step.done / step.total:.0%}")
        elif step.kind == THOUGHT:
            self._thoughts += step.text
            self._status(f"thinking, {len(self._thoughts.split())} words so far")
        elif step.kind == CALL:
            self._line(_called(step.call))
        elif step.kind == PROGRESS:
            amount = f"{step.done:g} of {step.total:g} " if step.total else ""
            self._status(f"{amount}{step.text}" or f"{step.done:g}")
        elif step.kind == RESULT:
            self._begun = time.monotonic()
            if step.text != NOT_WANTED:  # the user knows that
                first = step.text.strip().partition("\n")[0]
                self._line(f"  {first}", "yellow" if step.failed else "dim")

    def finish(self) -> None:
        self._clear()
        self._flow.finish()
        if self.reason == "length":
            text = "(It is not finished, because it is longer than allowed. Say: go on)"
            print(styled(text, "yellow", sys.stderr), file=sys.stderr)

    def _line(self, text: str, style: str = "dim") -> None:
        self._clear()
        self._flow.pause()
        text = " ".join(text.split("\n"))
        text = text if _fits(text) else f"{text[: width() - 2]}…"
        print(styled(text, style, sys.stderr), file=sys.stderr, flush=True)

    def _status(self, text: str) -> None:
        """A line that the next one replaces."""
        self._flow.pause()
        line = styled(f"  {text}"[: width() - 1], "dim", sys.stderr)
        print(f"\r\x1b[K{line}", end="", file=sys.stderr, flush=True)
        self._has_status = True

    def _clear(self) -> None:
        if self._has_status:
            print("\r\x1b[K", end="", file=sys.stderr, flush=True)
            self._has_status = False


class _Talk:
    """A conversation in a terminal."""

    def __init__(self, agent: Agent, dialog: _Dialog, home: Home, *, voice: bool) -> None:
        self._agent = agent
        self._dialog = dialog
        self._home = home
        self._voice = voice
        self._preparing: threading.Thread | None = None
        self._read = Step(READING)
        self._names: list[str] | None = None

    # -- one question -----------------------------------------------------

    def once(self, question: str, piped: str) -> int:
        if not question and not piped:
            question = self._listen()
            if not question:
                return 1
        content = self._attach(question)
        if piped:
            content = f"{content}\n\n```\n{piped.strip()}\n```" if question else piped
        try:
            self._answer(lambda cancel: self._ask_first(content, cancel))
        except ToolError as exc:
            raise HallwayError(str(exc)) from None
        return 0

    def _ask_first(self, content: str, cancel: CancelToken) -> Iterator[Step]:
        """A script may ask one question at a time. The model need not read all of it again."""
        yield from self._agent.recall(cancel=cancel)
        yield from self._ask(content, cancel)

    # -- many questions ---------------------------------------------------

    def loop(self) -> None:
        agent = self._agent
        name = agent.facts().get("name") or "The language model"
        print(f"{styled(name, 'bold')} with {len(agent.tools())} tools. /help shows more.")
        if self._voice:
            self._explain_voice()
        self._prepare()
        lines = _Lines(self._home, self._complete)
        interrupted = False
        while True:
            try:
                line = lines.read().strip()
                interrupted = False
            except EOFError:
                print()
                return
            except KeyboardInterrupt:
                print()
                if interrupted:
                    return
                print(styled("Ctrl+D ends the chat.", "dim"))
                interrupted = True
                continue
            try:
                if not self._do(line):
                    return
            except KeyboardInterrupt:
                print(styled("(stopped)", "dim"))
            except (HallwayError, ValueError) as exc:
                text = exc.message if isinstance(exc, RpcError) else str(exc)
                print(styled(text, "red"))

    def _do(self, line: str) -> bool:
        """Do what one line says. Returns False to end."""
        if not line:
            if self._voice:
                line = self._listen()
            if not line:
                return True
        elif line.startswith("/"):
            name, _, rest = line[1:].partition(" ")
            command = getattr(self, f"_do_{name}", None)
            if name == "exit":
                return False
            if command is not None:
                command(rest.strip())
            else:
                self._prompt(name, rest.strip())
            return True
        content = self._attach(line)
        self._answer(lambda cancel: self._ask(content, cancel))
        return True

    def _do_help(self, _: str) -> None:
        print(_HELP)
        prompts = self._agent.client.list_prompts()
        if prompts:
            print("\nPrompts:")
        for each in prompts:
            given = " ".join(
                f"{argument['name']}=" if argument.get("required") else f"[{argument['name']}=]"
                for argument in each.get("arguments") or ()
            )
            about = (each.get("description") or "").partition("\n")[0]
            print(f"  {styled('/' + each['name'], 'bold')} {given}  {styled(about, 'dim')}")

    def _do_tools(self, _: str) -> None:
        for each in self._agent.tools():
            about = (each.get("description") or "").partition("\n")[0]
            print(f"{styled(each['name'], 'bold')}  {styled(about, 'dim')}")

    def _do_files(self, search: str) -> None:
        known = names(self._agent.client)
        found = [name for name in known if search.lower() in name.lower()]
        if known and not found:
            print(f"No file has {search} in its name. The model can look into them: just ask.")
        else:
            print("\n".join(found) or "There are none. Share a folder with: hallway share FOLDER")

    def _do_clear(self, _: str) -> None:
        self._agent.messages.clear()
        print(styled("A new conversation.", "dim"))

    def _do_think(self, _: str) -> None:
        model = self._agent.model
        model.thinks = not model.thinks
        if model.thinks:
            print("If it can, it thinks before it answers now. That takes longer.")
        else:
            print("It answers at once again.")

    def _do_voice(self, _: str) -> None:
        self._voice = not self._voice
        if self._voice:
            self._explain_voice()
        else:
            print("Without voice again.")

    def _explain_voice(self) -> None:
        from ..device import voice

        if not voice.is_possible():
            self._voice = False
            raise HallwayError(
                "this needs Termux:API. In Termux, run: pkg install termux-api, and install "
                "the app Termux:API"
            )
        print("Press Enter to speak, or type as usual.")

    def _listen(self) -> str:
        from ..device import voice

        is_watched = sys.stderr.isatty()
        if is_watched:
            print(styled("  listening", "dim", sys.stderr), end="", file=sys.stderr, flush=True)
        try:
            heard = voice.listen()
        except ToolError as exc:
            raise HallwayError(str(exc)) from None
        finally:
            if is_watched:
                print("\r\x1b[K", end="", file=sys.stderr, flush=True)
        print(f"> {heard}" if heard else "Nothing was heard.", file=sys.stderr)
        return heard

    # -- asking the model -------------------------------------------------

    def _attach(self, question: str) -> Any:
        agent = self._agent
        return attach(
            question,
            agent.client,
            room=agent.result_room(),
            images=bool(agent.facts().get("images")),
        )

    def _ask(self, content: Any, cancel: CancelToken) -> Iterator[Step]:
        yield from self._wait_until_ready(cancel)
        messages = self._agent.messages
        messages.append({"role": "user", "content": content})
        yield from self._agent.run(messages, cancel=cancel)

    def _prompt(self, name: str, text: str) -> None:
        """Fill in a prompt of the server and let the model answer it."""
        client = self._agent.client
        known = {each["name"]: each for each in client.list_prompts()}
        if name not in known:
            raise HallwayError(f"there is no command and no prompt {name}; /help shows them")
        arguments = _arguments(known[name], text)

        def work(cancel: CancelToken) -> Iterator[Step]:
            result = client.get_prompt(
                name,
                arguments,
                on_progress=lambda done, total, message: self._dialog.tell(
                    Step(PROGRESS, message or "", done=done, total=total)
                ),
                cancel=cancel,
                timeout=3600,
            )
            messages = self._agent.messages
            for message in result["messages"]:
                words = text_of([message["content"]])
                messages.append({"role": message["role"], "content": words})
            if messages[-1]["role"] == "assistant":  # the prompt has the answer already
                yield Step(TEXT, messages[-1]["content"])
                yield Step(END, "stop")
                return
            yield from self._wait_until_ready(cancel)
            yield from self._agent.run(messages, cancel=cancel)

        self._answer(work)

    def _answer(self, work: Callable[[CancelToken], Iterator[Step]]) -> None:
        """Let the model answer, and show how it does."""
        messages = self._agent.messages
        before = len(messages)
        display = _Display()
        speaker: Speaker | None = None
        if self._voice:
            from ..device.voice import Speaker

            speaker = Speaker()

        def show(step: Step) -> None:
            display.show(step)
            if speaker is not None and step.kind == TEXT:
                speaker.say(step.text)

        try:
            self._dialog.follow(work, show)
            display.finish()
            if speaker is not None:
                speaker.finish()
        except BaseException as exc:
            display.finish()
            if speaker is not None:
                speaker.stop()
            if len(messages) == before or messages[-1].get("tool_calls") is not None:
                del messages[before:]
            elif messages[-1]["role"] != "assistant":
                # It has not answered. What it has said so far belongs to the conversation.
                if display.text:
                    messages.append({"role": "assistant", "content": display.text})
                else:
                    del messages[before:]
            if isinstance(exc, RequestCancelled):
                raise KeyboardInterrupt from None
            raise

    # -- getting ready ----------------------------------------------------

    def _prepare(self) -> None:
        """Let the model read about the tools while the user is still typing."""

        def run() -> None:
            with contextlib.suppress(HallwayError):
                for step in self._agent.prepare():
                    self._read = step

        self._preparing = threading.Thread(target=run, name="prepare", daemon=True)
        self._preparing.start()

    def _wait_until_ready(self, cancel: CancelToken) -> Iterator[Step]:
        """A second question would not make the model faster."""
        while self._preparing is not None and self._preparing.is_alive():
            cancel.raise_if_cancelled()
            yield self._read
            self._preparing.join(0.3)
        self._preparing = None

    def _complete(self, word: str) -> list[str]:
        """What the Tab key offers for the beginning of a word."""
        if word.startswith("/"):
            commands = ["clear", "exit", "files", "help", "think", "tools", "voice"]
            commands += [each["name"] for each in self._agent.client.list_prompts()]
            return [f"/{each} " for each in commands if each.startswith(word[1:])]
        if word.startswith("@"):
            found = names(self._agent.client)
            start = word[1:].strip('"').casefold()
            chosen = [each for each in found if each.casefold().startswith(start)]
            chosen = chosen or [each for each in found if start in each.casefold()]
            return [f'@"{each}" ' if " " in each else f"@{each} " for each in chosen]
        return []


def _arguments(prompt: dict[str, Any], text: str) -> dict[str, str]:
    """The arguments after the name of a prompt.

    If it needs only one, its name can be left out: ``/translate good morning``.
    """
    known = [argument["name"] for argument in prompt.get("arguments") or ()]
    needed = [a["name"] for a in prompt.get("arguments") or () if a.get("required")]
    words = shlex.split(text)
    if all(word.partition("=")[0] in known and "=" in word for word in words):
        return dict(word.split("=", 1) for word in words)
    if not known:
        raise ValueError(f"{prompt['name']} needs nothing more")
    if len(needed) > 1:
        raise ValueError(f"write it as: /{prompt['name']} " + " ".join(f"{n}=…" for n in needed))
    return {(needed or known)[0]: text}


class _Lines:
    """Reads what the user types, with the keys that are usual in a terminal."""

    def __init__(self, home: Home, complete: Callable[[str], list[str]]) -> None:
        self._found: list[str] = []
        self._complete = complete
        self._prompt = "> "
        self._save: Callable[[], object] | None = None
        try:
            import readline
        except ImportError:
            return
        path = os.path.join(home.data, "chat_history")
        # What was asked is nobody else's business.
        os.close(os.open(path, os.O_WRONLY | os.O_CREAT, 0o600))
        with contextlib.suppress(OSError):
            readline.read_history_file(path)
        readline.set_history_length(500)
        readline.set_completer_delims(" \t\n")
        readline.set_completer(self._offer)
        readline.parse_and_bind(
            "bind ^I rl_complete" if "libedit" in (readline.__doc__ or "") else "tab: complete"
        )
        self._save = lambda: readline.write_history_file(path)
        if sys.stdout.isatty() and not os.environ.get("NO_COLOR"):
            # readline has to know what takes no room on the screen.
            self._prompt = "\001\x1b[1m\002> \001\x1b[0m\002"

    def read(self) -> str:
        line = input(self._prompt)
        if line.strip() and self._save is not None:
            with contextlib.suppress(OSError):
                self._save()
        return line

    def _offer(self, word: str, number: int) -> str | None:
        if number == 0:
            try:
                self._found = self._complete(word)
            except HallwayError:
                self._found = []
        return self._found[number] if number < len(self._found) else None
