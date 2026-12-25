"""Stays connected to a device or another program, and notices what happens there.

Try it:  hallway plug my_tool address=192.168.1.20:5000
"""

import socket
from typing import Annotated

from hallway import Connector, Field, tool


# This one is for a lamp in the network that understands the lines "on" and "off",
# and sends a line whenever somebody presses one of its buttons. To try it without
# such a lamp, run its test.
class MyTool(Connector):
    """A lamp with buttons."""

    # The events that watch() sends, so that others know what they can wait for.
    sends = ("pressed",)

    # What can be set with "hallway plug". It is needed, unless it has a value here.
    address: Annotated[str, Field("Where it is in the network, such as 192.168.1.20:5000")]

    def open(self) -> None:
        """Runs before the first use, and again after a connection was lost."""
        host, _, port = self.address.rpartition(":")
        self._socket = socket.create_connection((host, int(port)), timeout=5)

    @tool(destructive=False)
    def switch(self, on: Annotated[bool, Field("true for on, false for off")]) -> str:
        """Turns the lamp on or off."""
        self._socket.sendall(b"on\n" if on else b"off\n")
        return "It is on." if on else "It is off."

    def watch(self) -> None:
        """Runs all the time on a thread of its own, as long as a server is there."""
        self._socket.settimeout(None)
        for line in self._socket.makefile(encoding="utf-8"):
            # A handler gets it with @on("my_tool.pressed").
            self.emit("pressed", button=line.strip())
        raise ConnectionError("the lamp is gone")  # so it is opened again later

    def close(self) -> None:
        """Runs when it is not needed any more. It does not matter if this fails."""
        self._socket.shutdown(socket.SHUT_RDWR)  # which also ends the loop in watch()
        self._socket.close()
