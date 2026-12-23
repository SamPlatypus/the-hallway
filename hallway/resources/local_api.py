"""Web services on the phone or in the local network as resources.

For example Syncthing, Home Assistant or the server of llama.cpp. They can only
be asked (GET). Whatever changes something should be a tool, which a client asks
its user about. Addresses in the internet are refused: this is a way to local
data, not out of the phone.
"""

from __future__ import annotations

import socket

from ..errors import ConfigError, NotFound, ToolError
from ..kit import mime
from ..kit.content import Embedded
from .resource import Resource

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Mapping
    from typing import Any

SECONDS = 10.0
MAX_BYTES = 2_000_000
_MAX_REDIRECTS = 3
_REDIRECTS = (301, 302, 303, 307, 308)


class SharedApi:
    """A web service that clients may ask.

    ``endpoints`` are paths with descriptions, which clients can list. All other
    paths can be asked too, unless ``only_endpoints`` is set. ``headers`` are
    sent with every request, such as a password. They are never shown.
    """

    def __init__(
        self,
        name: str,
        url: str,
        *,
        description: str | None = None,
        endpoints: Mapping[str, str] | None = None,
        headers: Mapping[str, str] | None = None,
        only_endpoints: bool = False,
        max_bytes: int = MAX_BYTES,
    ) -> None:
        from urllib.parse import urlsplit

        parts = urlsplit(url if "//" in url else f"http://{url}")
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ConfigError(f"{url} is not the address of a web service")
        if parts.username or parts.query or parts.fragment:
            raise ConfigError(f"{url} must consist of a host and a path only")
        if not name or not all(letter.isalnum() or letter in "-._" for letter in name):
            raise ConfigError(f"{name!r} cannot be the name of a web service")
        self.name = name.lower()
        self.scheme = parts.scheme
        self.host = parts.hostname
        self.port = parts.port or (443 if parts.scheme == "https" else 80)
        self.base = parts.path.rstrip("/")
        self.description = description
        self.endpoints = {path.lstrip("/"): text for path, text in (endpoints or {}).items()}
        self.headers = dict(headers or {})
        self.only_endpoints = only_endpoints
        self.max_bytes = max_bytes

    def __repr__(self) -> str:
        return f"<{type(self).__name__} {self.name}: {self.scheme}://{self.host}:{self.port}>"

    def resources(self) -> list[Resource]:
        found: list[Resource] = [_Endpoint(self, *endpoint) for endpoint in self.endpoints.items()]
        if not self.only_endpoints:
            found.append(_ApiTemplate(self))
        return found

    def get(self, path: str, query: str = "", seconds: float = SECONDS) -> tuple[bytes, str]:
        """Ask for something. Returns the data and its type."""
        import http.client

        target = f"{self.base}/{path}" + (f"?{query}" if query else "")
        for _ in range(_MAX_REDIRECTS + 1):
            connection = self._connect(seconds)
            try:
                connection.request("GET", target, headers={"Accept": "*/*", **self.headers})
                # An answer that is not read to its end has to be closed as well.
                with connection.getresponse() as answer:
                    if answer.status in _REDIRECTS:
                        target = self._redirected(target, answer.headers.get("Location", ""))
                        continue
                    data = answer.read(self.max_bytes + 1)
                    self._check(answer.status, answer.reason, path, data)
                    return data, answer.headers.get("Content-Type", "")
            except TimeoutError:
                raise ToolError(f"{self.name} did not answer within {seconds:.0f} s") from None
            except (OSError, http.client.HTTPException) as exc:
                raise ToolError(f"{self.name} cannot be reached: {exc}") from exc
            finally:
                connection.close()
        raise ToolError(f"{self.name} redirects in circles")

    def _connect(self, seconds: float) -> Any:
        """Connect to a local address, whatever the name of the host stands for."""
        import http.client
        import ipaddress

        try:
            found = socket.getaddrinfo(self.host, self.port, type=socket.SOCK_STREAM)
        except OSError as exc:
            raise ToolError(f"{self.name}: there is no host {self.host}") from exc
        for *_, address in found:
            if not ipaddress.ip_address(str(address[0]).partition("%")[0]).is_global:
                break
        else:
            raise ToolError(f"{self.host} is in the internet. Only local services can be shared.")
        if self.scheme == "https":
            connection: http.client.HTTPConnection = http.client.HTTPSConnection(
                self.host, self.port, timeout=seconds
            )
        else:
            connection = http.client.HTTPConnection(self.host, self.port, timeout=seconds)
        # Otherwise the name would be looked up again, maybe with another result.
        chosen = str(address[0]), self.port
        connection._create_connection = (  # type: ignore[attr-defined]
            lambda _, *options, **more: socket.create_connection(chosen, *options, **more)
        )
        return connection

    def _redirected(self, target: str, location: str) -> str:
        from urllib.parse import urljoin, urlsplit

        here = f"{self.scheme}://{self.host}:{self.port}"
        parts = urlsplit(urljoin(here + target, location))
        port = parts.port or (443 if parts.scheme == "https" else 80)
        if (parts.scheme, parts.hostname, port) != (self.scheme, self.host, self.port):
            raise ToolError(f"{self.name} wants to redirect to another server")
        return parts.path + (f"?{parts.query}" if parts.query else "")

    def _check(self, status: int, reason: str, path: str, data: bytes) -> None:
        if status in (404, 410):
            raise NotFound(f"{self.name} has no {path or '/'}")
        if status in (401, 403):
            raise ToolError(f"{self.name} refuses access to {path or '/'} ({status} {reason})")
        if not 200 <= status < 300:
            text = data[:300].decode("utf-8", "replace").strip()
            raise ToolError(f"{self.name} answered {status} {reason}: {text}")
        if len(data) > self.max_bytes:
            raise ToolError(f"The answer of {self.name} has more than {self.max_bytes} bytes")


def _embedded(uri: str, data: bytes, content_type: str) -> Embedded:
    kind = content_type.partition(";")[0].strip().lower() or "application/octet-stream"
    if mime.is_text(kind):
        encoding = content_type.partition("charset=")[2].strip(' "') or "utf-8"
        try:
            return Embedded(uri, data.decode(encoding, "replace"), kind)
        except LookupError:
            return Embedded(uri, data.decode("utf-8", "replace"), kind)
    return Embedded(uri, data, kind)


class _Endpoint(Resource):
    """Something that a service is known to offer."""

    abstract = True

    def __init__(self, api: SharedApi, path: str, description: str) -> None:
        from ..protocol.uri import RESERVED, UNRESERVED, quote

        self.uri = f"api://{api.name}/{quote(path, RESERVED | UNRESERVED)}"
        self.name = f"{api.name}/{path}"
        self.description = description
        self._api = api
        self._path = path
        super().__init__()

    def read(self) -> Embedded:
        path, _, query = self._path.partition("?")
        return _embedded(self.uri, *self._api.get(path, query))


class _ApiTemplate(Resource):
    """Anything that a service answers."""

    abstract = True

    def __init__(self, api: SharedApi) -> None:
        self.uri = f"api://{api.name}/{{+path}}{{?query*}}"
        self.name = api.name
        self.description = api.description or f"Any answer of the local web service {api.name}"
        self._api = api
        super().__init__()

    def read(self, path: str = "", query: dict[str, str] | None = None) -> Embedded:
        from urllib.parse import quote, urlencode

        text = urlencode(query or {})
        uri = f"api://{self._api.name}/{quote(path)}" + (f"?{text}" if text else "")
        return _embedded(uri, *self._api.get(quote(path), text))
