"""Asks the user before it changes something, and shows how far it is.

Try it:  hallway call my_tool days=30
"""

import os
import time
from typing import Annotated

from hallway import Context, Field, tool

# Of a file in the shared storage, Android knows when it was changed last.
NEEDS = {"write": ["~/storage/shared/Download"]}
FOLDER = os.path.expanduser("~/storage/shared/Download")


@tool(destructive=True, timeout=120)
def my_tool(
    ctx: Context,
    days: Annotated[int, Field("How many days old the files must be", minimum=1)] = 30,
) -> str:
    """Deletes old files from the download folder, after asking the user."""
    limit = time.time() - days * 86_400
    old = []
    if os.path.isdir(FOLDER):
        with os.scandir(FOLDER) as entries:
            old = sorted(
                entry.path
                for entry in entries
                if entry.is_file(follow_symlinks=False) and entry.stat().st_mtime < limit
            )
    if not old:
        return f"Nothing is older than {days} days."
    names = ", ".join(os.path.basename(path) for path in old[:5])
    more = f" and {len(old) - 5} more" if len(old) > 5 else ""
    # Newer apps run the function again from the start once the user has
    # answered. So first find out everything, then ask, then act.
    if not ctx.confirm(f"Delete {names}{more}?"):
        return "The user does not want that. Nothing was deleted."
    for count, path in enumerate(old, 1):
        os.remove(path)
        ctx.progress(count, len(old), os.path.basename(path))
    return f"Deleted: {names}{more}."
