"""A server that keeps running in the background, shared by all clients.

::

    from hallway import background

    background.start()            # unless it is running already
    background.status()["pid"]
    with background.client() as client:
        client.call_tool("now")
    background.refresh("lamp")    # have it look again what this connector offers
    background.stop()

Every function takes the ``home`` of the server, usually ``~/.hallway``. The
server does what the ``config.json`` in there says, and the ``hallway`` command
does the same things: ``hallway start``, ``stop``, ``restart`` and ``status``.
"""

from __future__ import annotations

import os
import sys

TYPE_CHECKING = False
if TYPE_CHECKING:
    from typing import Any

    from ..home import Home
    from .control import client, refresh, restart, start, status, stop

__all__ = ["client", "refresh", "restart", "start", "status", "stop"]

#: The method that tells how the server is. Only for programs of the same user.
STATUS = "hallway/status"
#: The method that makes it start again.
RESTART = "hallway/restart"
#: The method that makes it ask a connector what it offers now.
REFRESH = "hallway/refresh"
#: The number of the pipe on which a server says that it is running.
READY_VARIABLE = "HALLWAY_READY_FD"


def command(home: Home, *arguments: str) -> list[str]:
    """How to run ``hallway start`` in another process."""
    package = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return [sys.executable, package, "start", "--home", home.path, *arguments]


def __getattr__(name: str) -> Any:
    # The server itself lives in this package, too, and needs none of this.
    if name in __all__:
        from . import control

        return getattr(control, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
