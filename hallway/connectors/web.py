"""Requests to a web service in the local network as tools, without writing code::

    "lamp": {
        "url": "http://192.168.1.20",
        "headers": {"Authorization": "Bearer $LAMP_KEY"},
        "requests": {
            "switch": {
                "request": "PUT /light/{room}",
                "json": {"on": "{on}"},
                "description": "Turns a light on or off",
                "arguments": {"on": {"type": "boolean"}}
            },
            "state": "GET /state"
        }
    }

This makes the tools ``lamp_switch`` and ``lamp_state``. With ``openapi``, the
service describes its requests itself.
"""

from __future__ import annotations

import json
import re
import time
from typing import Annotated, Any

from ..device.service import LocalService
from ..errors import ConfigError, NotFound, ToolError
from ..kit.context import Context
from ..kit.hints import Field
from ..tools.tool import Tool
from .base import Connector
from .forms import MISSING, Arguments, Form, compiled, filled, forms_in

TYPE_CHECKING = False
if TYPE_CHECKING:
    from ..kit.item import Item
    from ..server.cancel import CancelToken

#: An answer with more bytes than this is refused.
MAX_BYTES = 4_000_000
_REQUEST = re.compile(r"(?:([A-Z]+)\s+)?(/\S*)")
_READING = ("GET", "HEAD")
_KNOWN = (
    "request",
    "description",
    "arguments",
    "json",
    "form",
    "text",
    "headers",
    "result",
    "read_only",
    "destructive",
)


class WebService(Connector):
    """A web service on the phone or in the local network."""

    limits_itself = True

    url: Annotated[str, Field("Its address, such as http://192.168.1.20")]
    requests: Annotated[
        dict[str, str | dict[str, Any]],
        Field("The tools by name, such as: GET /state, or an object with more details"),
    ] = {}
    openapi: Annotated[
        str | None,
        Field("The path of its description, such as /openapi.json, or a file on the phone"),
    ] = None
    headers: Annotated[dict[str, str], Field("Sent with every request, such as a password")] = {}

    def __init__(self, **settings: Any) -> None:
        super().__init__(**settings)
        self._service = LocalService("", self.url, self.headers)
        self._requests = [Request(self, name, each) for name, each in self.requests.items()]

    def items(self) -> list[Item]:
        self._service.name = self.name
        return [*super().items(), *self._requests]

    def open(self) -> None:
        self._service.address()  # says at once if it is in the internet
        if self.openapi is None:
            return
        from .openapi import requests_in

        self.add(
            *(
                Request(self, name, each)
                for name, each in requests_in(self._description()).items()
                if name not in self.requests
            )
        )

    def _description(self) -> Any:
        """The OpenAPI document."""
        assert self.openapi is not None
        if self.openapi.startswith("/") and not self.openapi.startswith("//"):
            data, _ = self.send("GET", self.openapi, seconds=self.start_seconds)
        else:
            from ..device.paths import expand_path

            path = expand_path(self.openapi)
            try:
                with open(path, "rb") as file:
                    data = file.read()
            except OSError as exc:
                raise ToolError(f"{self.openapi}: {exc.strerror}") from None
        try:
            return json.loads(data)
        except ValueError:
            raise ToolError(f"{self.openapi} is not JSON") from None

    def send(
        self,
        method: str,
        target: str,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
        *,
        seconds: float | None = None,
        cancel: CancelToken | None = None,
    ) -> tuple[bytes, str]:
        """Send a request. Returns the answer and its type. Raises :class:`ToolError`."""
        import http.client

        service = self._service
        limit = time.monotonic() + (seconds or self.timeout or 30.0)
        connection = service.connect(limit - time.monotonic())
        forget = cancel.on_cancel(lambda: _hang_up(connection)) if cancel is not None else None
        try:
            everything = {"Accept": "*/*", **service.headers, **(headers or {})}
            connection.request(method, service.base + target, body, everything)
            # An answer that is not read to its end has to be closed as well.
            with connection.getresponse() as answer:
                data = answer.read(MAX_BYTES + 1)
                self._check(answer.status, answer.reason, target, data)
                return data, answer.headers.get("Content-Type", "")
        except TimeoutError:
            raise ToolError(f"{self.name} did not answer in time") from None
        except (OSError, http.client.HTTPException, ValueError) as exc:
            if cancel is not None:
                cancel.raise_if_cancelled()
            reason = getattr(exc, "strerror", None) or exc
            raise ToolError(f"{self.name} cannot be reached: {reason}") from exc
        finally:
            if forget is not None:
                forget()
            connection.close()

    def _check(self, status: int, reason: str, target: str, data: bytes) -> None:
        if len(data) > MAX_BYTES:
            raise ToolError(f"The answer of {self.name} has more than {MAX_BYTES} bytes")
        if status < 400:
            return  # after a form was sent, many services redirect to another page
        path = target.partition("?")[0]
        text = data[:500].decode("utf-8", "replace").strip()
        details = f": {text}" if text else ""
        if status in (404, 410):
            raise NotFound(f"{self.name} has no {path}{details}")
        if status in (401, 403):
            raise ToolError(f"{self.name} refuses access to {path} ({status} {reason}){details}")
        raise ToolError(f"{self.name} answered {status} {reason}{details}")


class Request(Tool):
    """One kind of request as a tool."""

    abstract = True

    def __init__(self, service: WebService, name: str, given: str | dict[str, Any]) -> None:
        self._service = service
        about = {"request": given} if isinstance(given, str) else given
        try:
            self._read(name, about)
        except ConfigError as exc:
            raise ConfigError(f"requests: {name}: {exc}") from None
        self.name = name
        super().__init__()

    def _read(self, name: str, about: dict[str, Any]) -> None:
        for key in about:
            if key not in _KNOWN:
                from ..prompts.filters import similar

                raise ConfigError(f"there is no detail {key}{similar(key, _KNOWN)}")
        bodies = [key for key in ("json", "form", "text") if key in about]
        if len(bodies) > 1:
            raise ConfigError(f"use only one of {' and '.join(bodies)}")
        match = _REQUEST.fullmatch(str(about.get("request", "")).strip())
        if match is None:
            raise ConfigError('"request" has to look like: GET /state')
        method = match[1] or ("POST" if bodies else "GET")
        if bodies and method in _READING:
            raise ConfigError(f"{method} cannot send {bodies[0]}")
        self.method = method
        path, _, query = match[2].partition("?")
        self._path = Form(path)
        self._query = []
        for pair in filter(None, query.split("&")):
            key, equals, value = pair.partition("=")
            self._query.append((key, Form(value) if equals else None))
        self._kind = bodies[0] if bodies else ""
        self._body = compiled(about[self._kind]) if bodies else None
        if self._kind == "form" and not isinstance(self._body, dict):
            raise ConfigError("form has to be an object with a text for each field")
        self._headers = {key: Form(value) for key, value in (about.get("headers") or {}).items()}
        self._result = about.get("result")
        forms = [(self._path, True)]
        forms += [(form, False) for _, form in self._query if form is not None]
        forms += [(form, False) for form in self._headers.values()]
        forms += [(form, self._kind != "form") for form in forms_in(self._body)]
        self._arguments = Arguments(forms, about.get("arguments"))
        self.input_schema = self._arguments.schema
        self.description = about.get("description") or f"{method} {path} of {self._service.url}"
        reads = method in _READING
        self.read_only = about.get("read_only", reads or None)
        self.destructive = about.get("destructive", True if method == "DELETE" else None)
        self.idempotent = True if method in ("PUT", "DELETE") else None

    def run(self, ctx: Context, **given: Any) -> Any:
        from urllib.parse import quote, quote_plus, urlencode

        from ..kit.inline import request_of

        values = self._arguments.complete(given)

        def in_path(text: str) -> str:
            if text in (".", ".."):
                raise ToolError(f"{text} cannot be a part of an address")
            return quote(text, safe="")

        path = self._path.fill(values, in_path)
        if path is None:
            missing = next(p.name for p in self._path.places if values.get(p.name) is None)
            raise ToolError(f"{missing} is missing.")
        pairs = []
        for key, form in self._query:
            text = None if form is None else form.fill(values, quote_plus)
            if form is None or text is not None:
                pairs.append(key if form is None else f"{key}={text}")
        target = path + (f"?{'&'.join(pairs)}" if pairs else "")
        headers = {}
        for key, form in self._headers.items():
            text = form.fill(values)
            if text is not None:
                headers[key] = " ".join(text.split())
        body = None
        if self._kind:
            content = filled(self._body, values)
            if content is MISSING:
                content = None if self._kind == "json" else ""
            if self._kind == "json":
                headers.setdefault("Content-Type", "application/json")
                body = json.dumps(content, ensure_ascii=False).encode()
            elif self._kind == "form":
                headers.setdefault("Content-Type", "application/x-www-form-urlencoded")
                body = urlencode(content, doseq=True).encode()
            else:
                headers.setdefault("Content-Type", "text/plain; charset=utf-8")
                body = str(content).encode()
        elif self.method not in _READING:
            body = b""  # so that the service is told that there is none
        cancel = request_of(ctx).cancel
        data, kind = self._service.send(self.method, target, body, headers, cancel=cancel)
        return self._answer(data, kind)

    def _answer(self, data: bytes, content_type: str) -> Any:
        from ..kit import mime
        from ..kit.content import Audio, Image

        kind = content_type.partition(";")[0].strip().lower()
        if not data.strip():
            return "Done."
        if kind.startswith("image/") and kind != "image/svg+xml":
            return Image(data, kind)
        if kind.startswith("audio/"):
            return Audio(data, kind)
        if "json" in kind or not kind:
            try:
                value = json.loads(data)
            except ValueError:
                pass
            else:
                return pick(value, self._result) if self._result else value
        if kind and not mime.is_text(kind):
            return f"Done. The answer has {len(data)} bytes of the type {kind}."
        encoding = content_type.partition("charset=")[2].partition(";")[0].strip(' "') or "utf-8"
        try:
            return data.decode(encoding, "replace")
        except LookupError:
            return data.decode("utf-8", "replace")


def pick(data: Any, wanted: Any) -> Any:
    """The part of an answer that matters.

    ``wanted`` is a path such as ``attributes.brightness`` or ``*.name``, where ``*``
    stands for every element. An object with paths makes a new object.
    """
    if isinstance(wanted, dict):
        return {name: pick(data, path) for name, path in wanted.items()}
    if isinstance(wanted, list):
        return {str(path).rpartition(".")[2]: pick(data, path) for path in wanted}
    steps = str(wanted).split(".")
    for index, step in enumerate(steps):
        if step == "*" and isinstance(data, (list, dict)):
            rest = ".".join(steps[index + 1 :])
            each = data if isinstance(data, list) else data.values()
            return [pick(one, rest) if rest else one for one in each]
        if isinstance(data, dict):
            data = data.get(step)
        elif isinstance(data, list) and step.lstrip("-").isdigit():
            data = data[int(step)] if -len(data) <= int(step) < len(data) else None
        else:
            return None
    return data


def _hang_up(connection: Any) -> None:
    import socket

    try:
        connection.sock.shutdown(socket.SHUT_RDWR)
    except (AttributeError, OSError):
        pass  # it is not connected
