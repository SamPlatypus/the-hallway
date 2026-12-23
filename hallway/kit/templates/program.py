"""Runs a program and tells the model what it found out.

Try it:  hallway call my_tool
"""

import json
import subprocess

from hallway import ToolError, tool

# The programs of the Termux:API app reach sensors, notifications, the clipboard
# and much more. See https://wiki.termux.com/wiki/Termux:API
NEEDS = {"programs": ["termux-battery-status"]}
COMMAND = ["termux-battery-status"]


@tool(read_only=True, timeout=15)
def my_tool() -> str:
    """Tells how full the battery of the phone is and whether it is charging."""
    try:
        done = subprocess.run(COMMAND, capture_output=True, text=True, timeout=10, check=False)
    except FileNotFoundError:
        raise ToolError(
            f"{COMMAND[0]} is not installed. The user can install the app Termux:API and "
            "run: pkg install termux-api"
        ) from None
    except subprocess.TimeoutExpired:
        raise ToolError("There was no answer. Is the app Termux:API installed?") from None
    if done.returncode != 0:
        raise ToolError(f"{COMMAND[0]} failed: {done.stderr.strip()}")
    # Pick what matters. Everything else only fills the model's memory.
    status = json.loads(done.stdout)
    return f"{status['percentage']}%, {status['status'].lower().replace('_', ' ')}"
