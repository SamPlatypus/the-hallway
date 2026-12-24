"""Finding the servers that run on this device.

A server writes a record into the registry when it starts and removes it when
it stops. If it was killed, the record stays behind, and whoever reads the list
next removes it. There is no heartbeat, because waking up regularly just to say
"still here" would cost battery.
"""

from __future__ import annotations

import os
import time

TYPE_CHECKING = False
if TYPE_CHECKING:
    from typing import Any

    from ..client import Client
    from ..server.core import Server
    from .store import Store


class RunningServer:
    """A server that was running a moment ago."""

    __slots__ = ("endpoints", "name", "pid", "since", "version")

    def __init__(self, record: dict[str, Any]) -> None:
        self.name: str = record["name"]
        self.version: str = record["version"]
        self.pid: int = record["pid"]
        self.since: float = record["since"]
        #: How to reach it, e.g. ``{"type": "unix", "path": ...}`` or
        #: ``{"type": "http", "url": ...}``. Empty if it talks over stdio.
        self.endpoints: list[dict[str, Any]] = record["endpoints"]

    def connect(self, *, token: str | None = None, **options: Any) -> Client:
        """Return a client for it that is not connected yet.

        ``token`` is the password of the HTTP endpoint. The Unix socket, which
        is preferred, does not need one.
        """
        from ..client import Client

        by_type = {endpoint["type"]: endpoint for endpoint in self.endpoints}
        if "unix" in by_type:
            return Client.unix(by_type["unix"]["path"], **options)
        if "http" in by_type:
            return Client.http(by_type["http"]["url"], token=token, **options)
        raise ConnectionError(f"{self.name} (process {self.pid}) does not accept connections")

    def __repr__(self) -> str:
        return f"<RunningServer {self.name} pid={self.pid}>"


def running(store: Store, name: str | None = None) -> list[RunningServer]:
    """The servers that are running now, the newest first."""
    found = []
    for instance, record in store.servers().items():
        if process_start(record["pid"]) != record["started"]:
            store.set_server(instance, None)
        elif name is None or record["name"] == name:
            found.append(RunningServer(record))
    return sorted(found, key=lambda server: -server.since)


def announce(store: Store, instance: str, server: Server) -> None:
    pid = os.getpid()
    endpoints = [transport.endpoint() for transport in server.open_transports]
    record = {
        "name": server.name,
        "version": server.version,
        "pid": pid,
        "started": process_start(pid),
        "since": time.time(),
        "endpoints": [endpoint for endpoint in endpoints if endpoint is not None],
    }
    store.set_server(instance, record)


def process_start(pid: int) -> str | None:
    """When a process started, in a unit that only serves for comparison.

    None if there is no such process. Process ids are reused, so the id alone
    does not tell whether it is still the same process.
    """
    try:
        with open(f"/proc/{pid}/stat", "rb") as file:
            # The second field is the program's name in parentheses, which may
            # contain anything. The start time is number 22.
            return file.read().rpartition(b")")[2].split()[19].decode()
    except (OSError, IndexError):
        pass
    if os.path.exists("/proc/self/stat"):
        return None
    try:  # a system without /proc
        os.kill(pid, 0)
    except OSError:
        return None
    return "unknown"
