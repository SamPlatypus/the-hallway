"""A program as a tool: ``hallway plug backup --run '~/bin/backup.sh {folder}'``.

No shell is involved. What a model writes ends up inside of one argument of the
program, whatever is in it, so it cannot become another command.
"""

from __future__ import annotations

import os
from typing import Annotated, Any

from ..errors import ConfigError, ToolError
from ..kit.context import Context
from ..kit.hints import Field
from ..tools.tool import Tool
from .base import Connector
from .forms import Arguments, Form, Place, as_text

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from ..kit.item import Item

    #: Arguments that are left out together if one of their values is missing.
    Group = list[Form]

#: These take a program as an argument, after this option.
_CODE = {
    **dict.fromkeys(("sh", "bash", "dash", "zsh", "ash", "mksh", "fish"), "c"),
    **dict.fromkeys(("python", "python3"), "c"),
    **dict.fromkeys(("perl", "ruby", "node", "lua"), "e"),
}
#: How many of the last lines explain a failure.
_LAST_LINES = 12


class Program(Connector):
    """A program that becomes a tool."""

    limits_itself = True
    timeout = 60.0

    run: Annotated[
        str | list[str | list[str]],
        Field(
            "The program and its arguments, such as: ffmpeg -i {file} [-ss {start}] {result}. "
            "What is in [ ] is left out if a value in it is missing"
        ),
    ]
    description: Annotated[str, Field("What the model reads about it")] = ""
    arguments: Annotated[
        dict[str, str | dict[str, Any]], Field("A description or a JSON Schema for each {place}")
    ] = {}
    input: Annotated[str | None, Field("What the program reads, such as {text}")] = None
    cwd: Annotated[str, Field("The folder in which it runs")] = "~"
    env: Annotated[dict[str, str], Field("Variables for the program, such as a password")] = {}
    read_only: Annotated[bool, Field("Whether it changes nothing")] = False
    destructive: Annotated[bool | None, Field("Whether it can delete or overwrite something")] = (
        None
    )

    def __init__(self, **settings: Any) -> None:
        super().__init__(**settings)
        self._command = _groups(self.run)
        self._input = None if self.input is None else Form(self.input)
        _refuse_code(self._command)
        forms = [(form, not can_go) for can_go, group in self._command for form in group]
        if self._input is not None:
            forms.append((self._input, True))
        self._arguments = Arguments(forms, self.arguments)
        self._path = ""

    def items(self) -> list[Item]:
        return [_ProgramTool(self)]

    def open(self) -> None:
        """Say at once if there is no such program."""
        self._path = self._find()

    def _find(self) -> str:
        from ..device import programs

        name = self._command[0][1][0].text
        found = programs.find(at_home(name), self.env.get("PATH"))
        if found is None:
            if os.path.exists(at_home(name)) and os.path.dirname(name):
                raise ToolError(f"{name} may not be run. Allow it with: chmod +x {name}")
            raise ToolError(f"there is no program {name}")
        return found

    def command(self, values: Mapping[str, Any]) -> list[str]:
        """The program and its arguments, with these values."""
        found = [self._path or self._find()]
        for index, (is_optional, forms) in enumerate(self._command):
            filled: list[str] = []
            for form in forms[1:] if index == 0 else forms:
                place = form.only
                value = values.get(place.name) if place is not None else None
                if place is not None and place.text is not None and not value:
                    continue  # {loud:--volume=100}, but it shall not be loud
                if place is not None and place.text is None and isinstance(value, list):
                    texts: Sequence[str] = [as_text(each) for each in value]
                else:
                    text = form.fill(values)
                    if text is None:
                        if is_optional:
                            break
                        missing = next(p.name for p in form.places if values.get(p.name) is None)
                        raise ToolError(f"{missing} is missing.")
                    texts = [text]
                if isinstance(form.parts[0], Place) and form.parts[0].text is None:
                    _refuse_options(form.parts[0].name, texts, [*found, *filled])
                filled += texts
            else:
                found += filled
        return found


class _ProgramTool(Tool):
    abstract = True

    def __init__(self, program: Program) -> None:
        self._program = program
        self.name = program.name.replace("-", "_")
        self.description = program.description or f"Runs {program._command[0][1][0].text}."
        self.read_only = program.read_only or None
        self.destructive = program.destructive
        self.input_schema = program._arguments.schema
        super().__init__()

    def run(self, ctx: Context, **values: Any) -> Any:
        from ..config import own_environment
        from ..device import programs
        from ..device.paths import expand_path
        from ..kit.inline import request_of

        program = self._program
        values = program._arguments.complete(values)
        command = program.command(values)
        name = os.path.basename(command[0])
        folder = expand_path(program.cwd)
        text = None if program._input is None else program._input.fill(values)
        count = 0

        def show(line: str) -> None:
            nonlocal count
            count += 1
            ctx.progress(count, None, line[:200])

        try:
            done = programs.run(
                command,
                text=text,
                seconds=program.timeout,
                cancel=request_of(ctx).cancel,
                cwd=folder,
                env={**own_environment(), **program.env},
                on_line=show,
            )
        except programs.TooSlow:
            raise ToolError(f"{name} was ended after {program.timeout:g} seconds.") from None
        except OSError as exc:
            if exc.filename == folder and not os.path.isdir(folder):
                raise ToolError(f"there is no folder {program.cwd}") from None
            raise ToolError(f"{name} cannot be started: {exc.strerror}") from None
        if done.code != 0:
            what = f"was ended by signal {-done.code}" if done.code < 0 else f"failed ({done.code})"
            lines = (done.messages.strip() or done.text).splitlines()[-_LAST_LINES:]
            raise ToolError(f"{name} {what}: " + "\n".join(lines) if lines else f"{name} {what}.")
        return _result(done.output, done.text)


def _result(output: bytes, text: str) -> Any:
    from ..kit import mime
    from ..kit.content import Audio, Image

    kind = mime.by_content(output[:64])
    if kind is not None and kind.startswith("image/"):
        return Image(output, kind)
    if kind is not None and kind.startswith("audio/"):
        return Audio(output, kind)
    if b"\0" in output[:8192]:
        return f"Done. It returned {len(output)} bytes that are not text."
    return text or "Done."


def at_home(text: str) -> str:
    """Do what a shell does with ``~/``."""
    if text == "~" or text.startswith("~/"):
        from ..device.paths import private_folder

        return private_folder() + text[1:]
    return text


def _groups(run: str | list[Any]) -> list[tuple[bool, Group]]:
    """The arguments, in groups of which some may be left out."""
    if isinstance(run, str):
        import shlex

        try:
            words = shlex.split(run)
        except ValueError as exc:
            raise ConfigError(f"run cannot be understood: {exc}") from None
        run = _nested(words)
    if not run or not isinstance(run[0], str) or not run[0].strip():
        raise ConfigError("run has to begin with the name of a program")
    if Form(run[0]).places:
        raise ConfigError("which program to run cannot depend on a model. Write its name")
    found: list[tuple[bool, Group]] = []
    for each in run:
        if isinstance(each, list):
            found.append((True, [Form(at_home(word)) for word in each]))
        elif found and not found[-1][0]:
            found[-1][1].append(Form(at_home(each)))
        else:
            found.append((False, [Form(at_home(each) if found else each)]))
    return found


def _nested(words: list[str]) -> list[Any]:
    """Turn ``[-ss`` ``{start}]`` into a list of its own."""
    found: list[Any] = []
    index = 0
    while index < len(words):
        if words[index].startswith("["):
            last = next((i for i in range(index, len(words)) if words[i].endswith("]")), None)
            if last is not None:
                group = words[index : last + 1]
                group[0] = group[0][1:]
                group[-1] = group[-1][:-1]
                group = [word for word in group if word]
                if any(Form(word).places for word in group):
                    found.append(group)
                    index = last + 1
                    continue
        found.append(words[index])
        index += 1
    return found


def _refuse_code(command: list[tuple[bool, Group]]) -> None:
    """A place inside of a script would let the model write a part of the script."""
    words = [form for _, group in command for form in group]
    option = _CODE.get(os.path.basename(words[0].text))
    if option is None:
        return
    for index, form in enumerate(words[1:], 1):
        text = form.text
        if text.startswith("-") and not text.startswith("--") and text.endswith(option):
            if index + 1 < len(words) and words[index + 1].places:
                raise ConfigError(
                    f"a {{place}} inside of the script after {text} could run anything. Pass the "
                    'value as an argument: ["sh", "-c", "echo \\"$1\\"", "sh", "{text}"]'
                )
            return


def _refuse_options(name: str, texts: Sequence[str], before: list[str]) -> None:
    """A value must not become an option such as ``--delete``."""
    if "--" in before:
        return
    for text in texts:
        if text.startswith("-") and text != "-":
            try:
                float(text)
            except ValueError:
                raise ToolError(f"{name} must not begin with -") from None
