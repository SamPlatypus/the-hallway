"""Does something by itself when something has happened.

Try it:  hallway emit my_tool.visit name=Ada
"""

import os
import time

from hallway import Context, Event, on, tool

# Everybody can say that something has happened: the command above, another
# plugin with ctx.emit("my_tool.visit", name="Ada"), or an app over HTTP. More
# than one event is possible, such as @on("my_tool.*", "door.open").
FILE = "visits.txt"


@on("my_tool.visit")
def remember(name: str, event: Event, ctx: Context) -> None:
    """Writes down who was here."""
    # The parameters are the data of the event, by their names. The function is
    # called once for each event, also if that was sent while no server was
    # running.
    when = time.strftime("%Y-%m-%d %H:%M", time.localtime(event.time))
    with open(os.path.join(ctx.data_dir, FILE), "a", encoding="utf-8") as file:
        file.write(f"{when}: {name}\n")


@tool(read_only=True)
def my_tool(ctx: Context) -> str:
    """Tells who was here lately."""
    try:
        with open(os.path.join(ctx.data_dir, FILE), encoding="utf-8") as file:
            return "".join(file.readlines()[-10:])
    except FileNotFoundError:
        return "Nobody was here yet."
