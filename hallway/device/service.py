"""Reaching web services on this phone or in the local network, and only there."""

from __future__ import annotations

import socket

from ..errors import ConfigError, ToolError

TYPE_CHECKING = False
if TYPE_CHECKING:
    import http.client
    from collections.abc import Mapping


class LocalService:
    """The address of a web service.

    Addresses in the internet are refused, whatever the name of the host stands
    for. ``headers`` are sent with every request, such as a password. They are
    never shown.
    """

    def __init__(self, name: str, url: str, headers: Mapping[str, str] | None = None) -> None:
        from urllib.parse import urlsplit

        parts = urlsplit(url if "//" in url else f"http://{url}")
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ConfigError(f"{url} is not the address of a web service")
        if parts.username or parts.query or parts.fragment:
            raise ConfigError(f"{url} must consist of a host and a path only")
        self.name = name
        self.scheme = parts.scheme
        self.host = parts.hostname
        self.port = parts.port or (443 if parts.scheme == "https" else 80)
        self.base = parts.path.rstrip("/")
        self.headers = dict(headers or {})

    def __repr__(self) -> str:
        return f"<{type(self).__name__} {self.name}: {self.origin}>"

    @property
    def origin(self) -> str:
        return f"{self.scheme}://{self.host}:{self.port}"

    def address(self) -> str | None:
        """The local address that the name of the host stands for.

        None if nobody knows the name right now, maybe because the phone is somewhere
        else. Raises :class:`ToolError` if it is in the internet.
        """
        import ipaddress

        try:
            found = socket.getaddrinfo(self.host, self.port, type=socket.SOCK_STREAM)
        except OSError:
            return None
        for *_, address in found:
            if not ipaddress.ip_address(str(address[0]).partition("%")[0]).is_global:
                return str(address[0])
        raise ToolError(f"{self.host} is in the internet. Only local services can be used.")

    def connect(self, seconds: float) -> http.client.HTTPConnection:
        """Prepare a connection to a local address. Raises :class:`ToolError`."""
        import http.client

        address = self.address()
        if address is None:
            raise ToolError(f"{self.name}: there is no host {self.host}")
        kind = http.client.HTTPSConnection if self.scheme == "https" else http.client.HTTPConnection
        connection = kind(self.host, self.port, timeout=seconds)
        # Otherwise the name would be looked up again, maybe with another result.
        chosen = address, self.port
        connection._create_connection = (  # type: ignore[attr-defined]
            lambda _, *options, **more: socket.create_connection(chosen, *options, **more)
        )
        return connection
