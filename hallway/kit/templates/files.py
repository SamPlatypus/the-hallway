"""Reads and writes the text files in one folder.

Try it:  hallway call my_tool_write name=shopping.txt text="milk, bread"
"""

import os
from typing import Annotated

from hallway import Field, ToolError, tool

# A plugin can only use what is listed here; everything else is refused. For a
# folder that other apps can see as well, run termux-setup-storage once and use
# "~/storage/shared/Documents" in both places.
NEEDS = {"write": ["~/notes"]}
FOLDER = os.path.expanduser("~/notes")

Name = Annotated[str, Field("The name of the file, such as shopping.txt")]


def _path(name: str) -> str:
    """Models get names wrong. Check them, and say what would be right."""
    if not name or os.path.basename(name) != name or name.startswith("."):
        raise ToolError(f"{name!r} is not a plain file name.")
    return os.path.join(FOLDER, name)


def _names() -> list[str]:
    if not os.path.isdir(FOLDER):
        return []
    return sorted(name for name in os.listdir(FOLDER) if not name.startswith("."))


@tool(read_only=True)
def my_tool_list() -> list[str]:
    """Lists the names of all notes."""
    return _names()


@tool(read_only=True)
def my_tool_read(name: Name) -> str:
    """Reads a note."""
    try:
        with open(_path(name), encoding="utf-8", errors="replace") as file:
            return file.read()
    except FileNotFoundError:
        known = ", ".join(_names()) or "none"
        raise ToolError(f"There is no note named {name}. There are: {known}.") from None


@tool(destructive=True, idempotent=True)
def my_tool_write(name: Name, text: Annotated[str, Field("The complete new text")]) -> str:
    """Creates a note, or replaces the text of one."""
    path = _path(name)
    os.makedirs(FOLDER, exist_ok=True)
    # Write a new file and move it into place. If the phone goes off in the
    # middle, the old note is still there.
    with open(path + ".new", "w", encoding="utf-8") as file:
        file.write(text)
    os.replace(path + ".new", path)
    return f"Saved {name}."
