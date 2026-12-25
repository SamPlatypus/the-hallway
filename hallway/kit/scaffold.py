"""``hallway new``: starting a plugin, a prompt or a connector from a template."""

from __future__ import annotations

import keyword
import os
import re

from ..errors import HallwayError

_TEMPLATES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "templates")
_TRY_IT = re.compile(r"^(?:# )?Try it: +(.*)$", re.MULTILINE)


class ScaffoldError(HallwayError):
    """The plugin cannot be created."""


def templates() -> dict[str, str]:
    """The names of the templates and what they are for."""
    found = {}
    for file in sorted(os.listdir(_TEMPLATES)):
        name, suffix = os.path.splitext(file)
        if suffix not in (".py", ".md") or name.startswith("_") or name.endswith("_test"):
            continue
        start = '"""' if suffix == ".py" else "# "
        found[name] = _read(file).partition(start)[2].partition("\n")[0]
    return found


def is_prompt(template: str) -> bool:
    """Whether a template is for a prompt, which is a text file."""
    return os.path.isfile(os.path.join(_TEMPLATES, f"{template}.md"))


def place_of(template: str) -> str:
    """The folder of a home that this belongs to: plugins, prompts or connectors."""
    if is_prompt(template):
        return "prompts"
    return "connectors" if template == "connector" else "plugins"


def plugin_name(text: str) -> str:
    """Turn "Word Count" into ``word_count``."""
    name = re.sub(r"[^a-z0-9]+", "_", text.strip().lower()).strip("_")
    if not name or not name[0].isalpha() or keyword.iskeyword(name) or len(name) > 40:
        raise ScaffoldError(f"{text!r} cannot be the name of a tool; use something like read_note")
    return name


def create(folder: str, name: str, template: str = "basic", *, test: bool = False) -> list[str]:
    """Write a new plugin or prompt, and a test for it. Returns the paths."""
    known = templates()
    if template not in known:
        raise ScaffoldError(f"unknown template {template!r}; there are: {', '.join(known)}")
    name = plugin_name(name)
    suffix = ".md" if is_prompt(template) else ".py"
    files = {os.path.join(folder, name + suffix): _read(template + suffix)}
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
