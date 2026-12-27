"""Plain addresses for apps that do not speak MCP.

An automation app, a widget or a script can use a tool with a single request::

    POST /api/tools/set_lamp      {"on": true}
    {"text": "The lamp is on."}

Every such request becomes one of MCP. So the same limits and the same log
apply, and a tool ends when the app hangs up.
"""

from __future__ import annotations

import base64
import json
import re

from ..protocol import jsonrpc, versions
from ..registry.references import look_up
from .base import Sink
from .http1 import HttpError

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable
    from typing import Any

    from ..registry.registry import Registry
    from .http import Exchange, HttpTransport

    #: Makes the response out of the result of an MCP request.
    Finish = Callable[[dict[str, Any]], None]

START = "/api"
DESCRIPTION = "/openapi.json"

_META = {
    versions.META_PROTOCOL_VERSION: versions.LATEST_MODERN,
    versions.META_CLIENT_INFO: {"name": "http api", "version": "1"},
    versions.META_CLIENT_CAPABILITIES: {},
}
#: The statuses for errors of MCP. Everything else is 500.
_STATUS = {
    jsonrpc.INVALID_PARAMS: 400,
    jsonrpc.INVALID_REQUEST: 400,
    jsonrpc.METHOD_NOT_FOUND: 404,
}
#: Keywords of a schema that contain schemas with names of their own, or any data, and those
#: that mean something else within a larger document.
_WITH_NAMES = ("properties", "patternProperties", "dependentSchemas")
_WITH_DATA = ("const", "default", "enum", "examples")
_LEFT_OUT = ("$defs", "definitions", "$id", "$schema")
_ERROR = {
    "description": "It did not work. The text says why.",
    "content": {
        "application/json": {
            "schema": {
                "type": "object",
                "properties": {
                    "error": {"type": "object", "properties": {"message": {"type": "string"}}}
                },
            }
        }
    },
}


class RestApi:
    """Offers tools, resources and prompts below ``/api``.

    ================================  =============================================
    ``GET /api/tools``                Which tools there are
    ``POST /api/tools/NAME``          Use one. The body holds the arguments
    ``GET /api/resources``            Which resources there are
    ``GET /api/read?uri=ADDRESS``     The content of one, such as a file
    ``GET /api/prompts``              Which prompts there are
    ``POST /api/prompts/NAME``        Fill one in
    ``GET /openapi.json``             The tools, in the form that other programs read
    ================================  =============================================
    """

    def __init__(self, registry: Registry) -> None:
        self._registry = registry
        #: By method and first part of the path. Others can add more.
        self.routes: dict[tuple[str, str], Callable[[Exchange, str], None]] = {
            ("GET", ""): self._index,
            ("GET", "tools"): self._tools,
            ("POST", "tools"): self._call,
            ("GET", "resources"): self._resources,
            ("GET", "read"): self._read,
            ("GET", "prompts"): self._prompts,
            ("POST", "prompts"): self._fill,
        }

    def install(self, transport: HttpTransport) -> None:
        transport.routes[START] = self.serve
        transport.routes[DESCRIPTION] = self.describe

    def serve(self, exchange: Exchange) -> None:
        """Answer a request. A :data:`~hallway.transport.http.Route`."""
        from urllib.parse import unquote

        request = exchange.request
        first, _, rest = request.path[len(START) :].strip("/").partition("/")
        method = "GET" if request.method == "HEAD" else request.method
        handler = self.routes.get((method, first))
        if handler is None:
            if any(first == known for _, known in self.routes):
                raise HttpError(405, f"{request.method} is not possible here")
            raise HttpError(404, "there is nothing at this path; GET /api says what there is")
        handler(exchange, unquote(rest))

    # -- what there is ----------------------------------------------------

    def _index(self, exchange: Exchange, _: str) -> None:
        server = exchange.server
        addresses = sorted(
            f"{method} {START}/{first}".rstrip("/") for method, first in self.routes if first
        )
        reply(exchange, {"name": server.name, "version": server.version, "addresses": addresses})

    def _tools(self, exchange: Exchange, name: str) -> None:
        def finish(found: dict[str, Any]) -> None:
            tools = [_simple_tool(tool) for tool in found["tools"]]
            if name:
                tools = [tool for tool in tools if tool["name"] == name]
                if not tools:
                    raise HttpError(404, f"there is no tool {name}")
            reply(exchange, tools[0] if name else tools)

        _Call(exchange, "tools/list", {}, finish, pages="tools")

    def _resources(self, exchange: Exchange, _: str) -> None:
        def finish(found: dict[str, Any]) -> None:
            reply(exchange, found["resources"])

        _Call(exchange, "resources/list", {}, finish, pages="resources")

    def _prompts(self, exchange: Exchange, _: str) -> None:
        def finish(found: dict[str, Any]) -> None:
            reply(exchange, found["prompts"])

        _Call(exchange, "prompts/list", {}, finish, pages="prompts")

    # -- using it ---------------------------------------------------------

    def _call(self, exchange: Exchange, name: str) -> None:
        self._must_exist("tool", name)

        def finish(result: dict[str, Any]) -> None:
            blocks = result.get("content") or []
            text = _text_of(blocks)
            if result.get("isError"):
                raise HttpError(422, text)
            value: dict[str, Any] = {"text": text}
            if "structuredContent" in result:
                value["data"] = result["structuredContent"]
            if any(block["type"] != "text" for block in blocks):
                value["content"] = blocks
            reply(exchange, value)

        params = {"name": name, "arguments": arguments_of(exchange)}
        _Call(exchange, "tools/call", params, finish)

    def _fill(self, exchange: Exchange, name: str) -> None:
        self._must_exist("prompt", name)

        def finish(result: dict[str, Any]) -> None:
            messages = result["messages"]
            text = _text_of([message["content"] for message in messages], "\n\n")
            reply(exchange, {"text": text, "messages": messages})

        # The arguments of prompts are always texts.
        arguments = {
            key: value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
            for key, value in arguments_of(exchange).items()
        }
        _Call(exchange, "prompts/get", {"name": name, "arguments": arguments}, finish)

    def _must_exist(self, kind: str, name: str) -> None:
        self._registry.refresh()
        if self._registry.get(kind, name) is None:
            raise HttpError(404, f"there is no {kind} {name}".rstrip())

    def _read(self, exchange: Exchange, _: str) -> None:
        uri = query_of(exchange).get("uri", "")
        if not uri:
            raise HttpError(400, "say what to read, such as /api/read?uri=phone://battery")

        def finish(result: dict[str, Any]) -> None:
            contents = result["contents"]
            if len(contents) != 1:
                reply(exchange, contents)
                return
            content = contents[0]
            if "blob" in content:
                body = base64.b64decode(content["blob"])
                kind = content.get("mimeType") or "application/octet-stream"
            else:
                body = content["text"].encode("utf-8", "replace")
                kind = f"{content.get('mimeType') or 'text/plain'}; charset=utf-8"
            # A page among the user's files must not act in the name of this server.
            exchange.add_header("Content-Security-Policy", "sandbox")
            exchange.add_header("X-Content-Type-Options", "nosniff")
            exchange.reply(200, body, kind)

        _Call(exchange, "resources/read", {"uri": uri}, finish)

    # -- for programs that read descriptions ------------------------------

    def describe(self, exchange: Exchange) -> None:
        """All tools as an OpenAPI document. Several AI programs can import it."""
        if exchange.request.method not in ("GET", "HEAD"):
            raise HttpError(405, "use GET")
        server = exchange.server
        host = exchange.request.headers.get("host") or exchange.transport.origin[7:]

        def finish(found: dict[str, Any]) -> None:
            shared: dict[str, Any] = {}
            components = {"schemas": shared}
            document: dict[str, Any] = {
                "openapi": "3.1.0",
                "info": {"title": server.title or server.name, "version": server.version},
                "servers": [{"url": f"http://{host}"}],
                "paths": {_path(tool["name"]): _operation(tool, shared) for tool in found["tools"]},
                "components": components,
            }
            if exchange.transport.token is not None:
                components["securitySchemes"] = {"token": {"type": "http", "scheme": "bearer"}}
                document["security"] = [{"token": []}]
            reply(exchange, document)

        _Call(exchange, "tools/list", {}, finish, pages="tools")


class _Call(Sink):
    """A request of MCP on behalf of an app, which gets a plain response."""

    can_stream = False

    def __init__(
        self,
        exchange: Exchange,
        method: str,
        params: dict[str, Any],
        finish: Finish,
        *,
        pages: str = "",
    ) -> None:
        """``pages`` is the name of the list in the results that comes in parts."""
        from ..server.connection import Connection

        self._exchange = exchange
        self._method = method
        self._finish = finish
        self._pages = pages
        self._found: list[Any] = []
        self._connection = Connection(
            exchange.server,
            name="http api",
            principal=exchange.transport.principal,
            allow_legacy=False,
            stateless=True,
        )
        exchange.on_close = self._close
        self._ask(params)

    def _close(self) -> None:
        self._connection.close("the app needs no answer any more")

    def _ask(self, params: dict[str, Any]) -> None:
        message = jsonrpc.request(1, self._method, {**params, "_meta": _META})
        self._connection.handle_request(message, self)

    def send(
        self,
        payload: bytes,
        kind: str,
        *,
        error_code: int | None = None,
        early: bool = False,
        **_: object,
    ) -> bool:
        if kind != jsonrpc.RESPONSE:
            return False
        message = json.loads(payload)
        early = early and error_code == jsonrpc.INTERNAL_ERROR
        # Not at once, because whoever calls this may hold a lock.
        self._exchange.reactor.call(self._answer, message, error_code, early)
        return True

    def abandon(self) -> None:
        self._exchange.finish()

    def _answer(self, message: dict[str, Any], error_code: int | None, early: bool) -> None:
        exchange = self._exchange
        if exchange.done:
            return
        try:
            if error_code is not None:
                error = message["error"]
                status = _STATUS.get(error_code, 500)
                if early:  # what was refused before it began can be tried again
                    status = 503
                elif status == 400 and "uri" in (error.get("data") or {}):
                    status = 404  # there is no such resource
                raise HttpError(status, error["message"])
            result = message["result"]
            if self._pages:
                self._found += result[self._pages]
                if "nextCursor" in result:
                    self._ask({"cursor": result["nextCursor"]})
                    return
                result = {self._pages: self._found}
            self._finish(result)
        except HttpError as exc:
            exchange.reply_error(exc)


# -- requests and responses -----------------------------------------------


def reply(exchange: Exchange, value: Any, status: int = 200) -> None:
    """Answer with JSON."""
    exchange.reply(status, jsonrpc.encode(value))


def query_of(exchange: Exchange) -> dict[str, str]:
    """What stands behind the question mark of the address."""
    from urllib.parse import parse_qsl

    return dict(parse_qsl(exchange.request.query, keep_blank_values=True))


def body_of(exchange: Exchange) -> Any:
    """The JSON in a request. None if there is nothing."""
    if exchange.transport.token is None:
        # Nothing proves that the request does not come from a web page.
        exchange.check_json()
    body = exchange.request.body
    if not body.strip():
        return None
    try:
        return json.loads(body)
    except (ValueError, RecursionError) as exc:
        raise HttpError(400, f"the body is not JSON: {exc}") from None


def arguments_of(exchange: Exchange) -> dict[str, Any]:
    """The arguments in a request. Some apps can only send forms."""
    kind = exchange.request.headers.get("content-type", "").partition(";")[0].strip().lower()
    if kind == "application/x-www-form-urlencoded" and exchange.transport.token is not None:
        from urllib.parse import parse_qsl

        text = exchange.request.body.decode("utf-8", "replace")
        if not text.lstrip().startswith("{"):  # curl -d calls everything a form
            return dict(parse_qsl(text, keep_blank_values=True))
    value = body_of(exchange)
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise HttpError(400, 'the body must be an object such as {"name": "value"}')
    return value


def _text_of(blocks: list[dict[str, Any]], between: str = "\n") -> str:
    return between.join(block["text"] for block in blocks if block["type"] == "text")


def _simple_tool(tool: dict[str, Any]) -> dict[str, Any]:
    """What an app has to know about a tool."""
    simple = {"name": tool["name"]}
    for name in ("title", "description"):
        if tool.get(name):
            simple[name] = tool[name]
    simple["parameters"] = tool["inputSchema"]
    simple["changes_something"] = not (tool.get("annotations") or {}).get("readOnlyHint", False)
    return simple


def _path(name: str) -> str:
    return f"{START}/tools/{name}"


def _operation(tool: dict[str, Any], shared: dict[str, Any]) -> dict[str, Any]:
    """A tool as an operation of OpenAPI, whose schemas are the same since 3.1."""
    schema = adapt(tool["inputSchema"], tool["name"], shared)
    answer: dict[str, Any] = {"text": {"type": "string"}}
    if tool.get("outputSchema"):
        answer["data"] = adapt(tool["outputSchema"], f"{tool['name']}.data", shared)
    result = {"type": "object", "properties": answer}
    return {
        "post": {
            "operationId": tool["name"],
            "summary": tool.get("title") or tool["name"],
            "description": tool.get("description", ""),
            "requestBody": {"content": {"application/json": {"schema": schema}}},
            "responses": {
                "200": {
                    "description": "What the tool says",
                    "content": {"application/json": {"schema": result}},
                },
                "default": _ERROR,
            },
        }
    }


def adapt(schema: Any, name: str, shared: dict[str, Any]) -> Any:
    """Make a schema fit into an OpenAPI document.

    There, ``#/$defs/Node`` would mean something in the whole document. So what a
    reference leads to is put into ``shared``, which becomes ``components/schemas``:
    the only place where all programs look for it. Its name begins with ``name``.
    """
    places: dict[str, str] = {}

    def place(reference: str) -> str:
        """Where a reference leads now. Empty if it leads nowhere."""
        target = look_up(reference, schema)
        if target is None:
            return ""
        if reference not in places:
            last = reference[1:].rpartition("/")[2]
            wanted = re.sub(r"[^A-Za-z0-9._-]", "_", f"{name}.{last}" if last else name)
            chosen, number = wanted, 1
            while chosen in shared:
                number += 1
                chosen = f"{wanted}_{number}"
            places[reference] = f"#/components/schemas/{chosen}"
            shared[chosen] = {}  # already there, because it may contain itself
            shared[chosen] = copy(target)
        return places[reference]

    def copy(part: Any) -> Any:
        if isinstance(part, list):
            return [copy(each) for each in part]
        if not isinstance(part, dict):
            return part
        found: dict[str, Any] = {}
        for key, value in part.items():
            if key == "$ref":
                if address := place(value):
                    found[key] = address
            elif key in _WITH_NAMES and isinstance(value, dict):
                found[key] = {name: copy(each) for name, each in value.items()}
            elif key in _WITH_DATA:
                found[key] = value
            elif key not in _LEFT_OUT:
                found[key] = copy(value)
        return found

    return copy(schema)
