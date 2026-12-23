"""``hallway new``: starting a plugin from a template."""

from __future__ import annotations

import keyword
import os
import re

from ..errors import HallwayError

_TEMPLATES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "templates")
_TRY_IT = re.compile(r"^Try it: +(.*)$", re.MULTILINE)


class ScaffoldError(HallwayError):
    """The plugin cannot be created."""


def templates() -> dict[str, str]:
    """The names of the templates and what they are for."""
    found = {}
    for file in sorted(os.listdir(_TEMPLATES)):
        if file.endswith(".py") and not file.endswith("_test.py") and file[0] != "_":
            found[file[:-3]] = _read(file).partition('"""')[2].partition("\n")[0]
    return found


def plugin_name(text: str) -> str:
    """Turn "Word Count" into ``word_count``."""
    name = re.sub(r"[^a-z0-9]+", "_", text.strip().lower()).strip("_")
    if not name or not name[0].isalpha() or keyword.iskeyword(name) or len(name) > 40:
        raise ScaffoldError(f"{text!r} cannot be the name of a tool; use something like read_note")
    return name


def create(folder: str, name: str, template: str = "basic", *, test: bool = False) -> list[str]:
    """Write a new plugin, and a test for it. Returns the paths."""
    known = templates()
    if template not in known:
        raise ScaffoldError(f"unknown template {template!r}; there are: {', '.join(known)}")
    name = plugin_name(name)
    files = {os.path.join(folder, f"{name}.py"): _read(f"{template}.py")}
    if test:
        files[os.path.join(folder, "tests", f"test_{name}.py")] = _read(f"{template}_test.py")
    for path in files:
        if os.path.exists(path):
            raise ScaffoldError(f"{path} exists already")
    names = {
        "my_tool": name,
        "MyTool": "".join(word.capitalize() for word in name.split("_")),
        "my-tool": name.replace("_", "-"),
    }
    for path, source in files.items():
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "x", encoding="utf-8") as file:
            for old, new in names.items():
                source = source.replace(old, new)  # noqa: PLW2901
            file.write(source)
    return list(files)


def example(path: str) -> str | None:
    """The command that shows a new plugin at work."""
    with open(path, encoding="utf-8") as file:
        match = _TRY_IT.search(file.read())
    return None if match is None else match[1]


def _read(file: str) -> str:
    with open(os.path.join(_TEMPLATES, file), encoding="utf-8") as source:
        return source.read()
