"""Data that apps can show and models can read: a small diary.

Everything has an address, such as my-tool://2026-01-31, and apps can list them.

Try it: hallway call add_to_my_tool text="It works"
"""

import os
from datetime import date

from hallway import Context, resource, tool


def days(ctx: Context) -> list[str]:
    """The days that have an entry, the last one first."""
    return sorted((name[:-4] for name in os.listdir(ctx.data_dir)), reverse=True)


# "index" lets apps list what there is, and "watch" tells them if it changes.
@resource("my-tool://{day}", index=days, watch="{day}.txt")
def my_tool(day: date, ctx: Context) -> str:
    """What was written on a day.

    Args:
        day: The day, such as 2026-01-31
    """
    # If there is no such file, the client is told that there is no such resource.
    with open(os.path.join(ctx.data_dir, f"{day}.txt"), encoding="utf-8") as file:
        return file.read()


@tool(destructive=False)
def add_to_my_tool(text: str, ctx: Context) -> str:
    """Adds a text to what was written today.

    Args:
        text: What to add
    """
    with open(os.path.join(ctx.data_dir, f"{date.today()}.txt"), "a", encoding="utf-8") as file:
        file.write(text + "\n")
    return f"Added to my-tool://{date.today()}"
