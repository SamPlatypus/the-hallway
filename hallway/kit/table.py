"""Rows as text: CSV for programs, and a short form for models."""

from __future__ import annotations

from ..errors import ToolError

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence
    from typing import Any

#: The longest text of a cell in the short form.
MAX_CELL = 200
#: The longest text of a whole table.
MAX_TEXT = 4_000_000


def to_csv(names: Sequence[str], rows: Iterable[Sequence[Any]]) -> str:
    """Rows as CSV with the names of the columns in the first line."""
    import csv
    import io

    file = io.StringIO()
    writer = csv.writer(file, lineterminator="\n")
    writer.writerow(names)
    for row in rows:
        writer.writerow([_cell(cell) for cell in row])
        if file.tell() > MAX_TEXT:
            raise ToolError("This is too much for one answer. Ask for fewer rows, with a limit.")
    return file.getvalue()


def to_dicts(names: Sequence[str], rows: Iterable[Sequence[Any]]) -> list[dict[str, Any]]:
    """Rows for a prompt or a program, each with the names of the columns."""
    if len(set(names)) < len(names):
        twice = next(name for name in names if names.count(name) > 1)
        raise ToolError(f"Two columns are called {twice}. Give one another name: {twice} AS other")
    return [dict(zip(names, map(_cell, row), strict=True)) for row in rows]


def from_csv(text: str) -> list[dict[str, str]]:
    """The rows of a CSV text, each with the names from its first line.

    Raises :class:`ValueError` if it is none.
    """
    import csv
    import io

    text = text.lstrip("\ufeff")
    first = text.partition("\n")[0]
    # Office programs separate the cells with semicolons in many countries.
    separator = max(",;\t", key=first.count)
    try:
        rows = csv.reader(io.StringIO(text, newline=""), delimiter=separator)
        names = [name.strip() for name in next(rows, [])]
        # A line may have fewer cells than there are names, or more.
        return [dict(zip(names, row)) for row in rows if row]  # noqa: B905
    except csv.Error as exc:
        raise ValueError(str(exc)) from None


def to_text(
    names: Sequence[str], rows: Iterable[Sequence[Any]], limit: int, room: int
) -> tuple[str, int, bool]:
    """Rows as a Markdown table without padding, which costs few tokens.

    Not more than ``limit`` rows and about ``room`` characters. Returns the
    table, the number of its rows and whether these are all.
    """
    lines = [" | ".join(names), " | ".join("---" for _ in names)]
    room -= len(lines[0]) + len(lines[1])
    count = 0
    for row in rows:
        line = " | ".join(_short(cell) for cell in row)
        room -= len(line) + 1
        if count == limit or (room < 0 and count):
            return "\n".join(lines), count, False
        lines.append(line)
        count += 1
    return "\n".join(lines), count, True


def _cell(cell: Any) -> Any:
    return f"[{len(cell)} bytes]" if isinstance(cell, bytes) else cell


def _short(cell: Any) -> str:
    if cell is None:
        return ""
    text = " ".join(str(_cell(cell)).split())
    return text if len(text) <= MAX_CELL else text[: MAX_CELL - 1] + "…"
