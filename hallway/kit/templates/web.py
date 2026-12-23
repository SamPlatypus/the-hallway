"""Talks to a device in the home network over HTTP.

Try it:  hallway call my_tool room=kitchen on=yes
"""

import json
import os
import urllib.error
import urllib.request
from typing import Annotated, Literal

from hallway import Field, ToolError, tool

# "network" lists the machines that this plugin may talk to, "env" the variables
# that it may see. That is the place for passwords: the model never gets them.
NEEDS = {"network": ["192.168.1.20"], "env": ["LAMP_TOKEN"]}
ADDRESS = "http://192.168.1.20/api"


@tool(destructive=False, idempotent=True, open_world=True, timeout=15)
def my_tool(
    room: Annotated[Literal["kitchen", "bedroom", "hall"], Field("Where the lamp is")],
    on: Annotated[bool, Field("True to turn it on, false to turn it off")],
) -> str:
    """Turns the light in a room on or off."""
    request = urllib.request.Request(
        f"{ADDRESS}/lamps/{room}",
        data=json.dumps({"on": on}).encode(),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {os.environ.get('LAMP_TOKEN', '')}",
        },
        method="PUT",
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as reply:
            reply.read()
    except urllib.error.HTTPError as exc:
        raise ToolError(f"The lamp answered: {exc.code} {exc.reason}") from None
    except (urllib.error.URLError, TimeoutError):
        raise ToolError("The lamp cannot be reached. Is the phone at home?") from None
    return f"The light in the {room} is {'on' if on else 'off'}."
