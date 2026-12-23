"""Remembers things in a database of its own.

Try it:  hallway call my_tool_add text="The spare key is in the blue box"
"""

import os
import sqlite3
from contextlib import closing
from typing import Annotated, TypedDict

from hallway import Context, Field, ToolError, tool

# Every plugin has a directory for its own files, ctx.data_dir. It can always be
# used, so there is nothing to list in NEEDS. To look into the database of
# another program, list its file under "read" and open it like this:
#     sqlite3.connect(f"file:{path}?mode=ro", uri=True)


class Entry(TypedDict):
    id: int
    text: str
    day: str


def _open(ctx: Context) -> sqlite3.Connection:
    database = sqlite3.connect(os.path.join(ctx.data_dir, "my_tool.db"))
    database.row_factory = sqlite3.Row
    database.execute(
        "CREATE TABLE IF NOT EXISTS entry (id INTEGER PRIMARY KEY, text TEXT NOT NULL,"
        " day TEXT NOT NULL DEFAULT (date('now', 'localtime')))"
    )
    return database


@tool(destructive=False)
def my_tool_add(ctx: Context, text: Annotated[str, Field("What to remember")]) -> str:
    """Remembers a fact that the user wants to keep."""
    with closing(_open(ctx)) as database, database:
        cursor = database.execute("INSERT INTO entry (text) VALUES (?)", (text,))
        return f"Remembered as number {cursor.lastrowid}."


@tool(read_only=True)
def my_tool_find(
    ctx: Context,
    word: Annotated[str, Field("A word that the text contains, or nothing for all")] = "",
) -> list[Entry]:
    """Finds facts that were remembered, the latest first."""
    pattern = word.replace("!", "!!").replace("%", "!%").replace("_", "!_")
    with closing(_open(ctx)) as database:
        rows = database.execute(
            "SELECT id, text, day FROM entry WHERE text LIKE ? ESCAPE '!'"
            " ORDER BY id DESC LIMIT 20",
            (f"%{pattern}%",),
        )
        return [Entry(id=row["id"], text=row["text"], day=row["day"]) for row in rows]


@tool(destructive=True, idempotent=True)
def my_tool_forget(ctx: Context, id: Annotated[int, Field("The number of the fact")]) -> str:
    """Forgets a fact."""
    with closing(_open(ctx)) as database, database:
        if not database.execute("DELETE FROM entry WHERE id = ?", (id,)).rowcount:
            raise ToolError(f"There is no fact with the number {id}.")
    return "Forgotten."
