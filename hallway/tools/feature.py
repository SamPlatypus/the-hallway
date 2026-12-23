"""``tools/list`` and ``tools/call``."""

from __future__ import annotations

import threading
import time

from .. import log
from ..errors import CannotAsk, RpcError, ToolError
from ..kit import content
from ..kit.inline import Shelf
from ..protocol import jsonrpc
from ..registry import listing
from ..throttle import Throttle
from .checks import check_arguments, check_result

TYPE_CHECKING = False
if TYPE_CHECKING:
    from typing import Any

    from ..registry.registry import Entry, Registry
    from ..server.context import RequestContext
    from ..server.core import Server

_log = log.get("tools")


class Tools:
    """The part of a server that offers tools.

    ``timeout`` applies to the application's own tools that do not set one.
    ``max_text`` limits how many characters of text a result may have, because
    a model cannot use a text that fills its memory. ``calls_per_minute`` stops
    a model that calls tools in an endless loop.
    """

    name = "tools"

    def __init__(
        self,
        registry: Registry,
        *,
        timeout: float | None = 30.0,
        max_text: int = 20_000,
        calls_per_minute: int = 120,
        repair: bool = True,
        data_dir: str = "",
    ) -> None:
        self.registry = registry
        self.max_text = max_text
        self.repair = repair
        self._shelf = Shelf(registry, "tools", seconds=timeout)
        self._shelf.data_dir = data_dir
        self._rate = _Rate(calls_per_minute)
        self._server: Server | None = None
        #: Per tool: the entry it was found for and its header parameters.
        self._headers: dict[str, tuple[Entry, dict[str, tuple[str, ...]]]] = {}

    def add(self, *things: Any) -> None:
        """Offer functions marked with ``@tool``, :class:`Tool` objects or classes.

        May also be called while the server is running.
        """
        from .tool import FunctionTool, Tool

        ready = []
        for thing in things:
            plain = callable(thing) and not isinstance(thing, (Tool, type))
            if plain and not hasattr(thing, "__hallway__"):
                thing = FunctionTool(thing)  # noqa: PLW2901 - without any options
            ready.append(thing)
        self._shelf.add(*ready)

    def remove(self, name: str) -> bool:
        """Withdraw a tool that was added with :meth:`add`."""
        return self._shelf.remove("tool", name)

    # -- as a part of a server --------------------------------------------

    def install(self, server: Server) -> None:
        self._server = server
        listing.install(server, self.registry, "tool")
        server.method("tools/call", self._call, lane="heavy")
        server.param_headers = self._header_parameters

    def capabilities(self, era: str) -> dict[str, Any]:
        return {"tools": {"listChanged": True}}

    def start(self) -> None:
        self._shelf.publish()

    def stop(self) -> None:
        pass

    def _header_parameters(self, name: str) -> dict[str, tuple[str, ...]]:
        entry = self.registry.get("tool", name)
        if entry is None:
            return {}
        known = self._headers.get(name)
        if known is None or known[0] is not entry:
            from ..registry.headers import header_parameters

            known = self._headers[name] = (
                entry,
                header_parameters(entry.definition["inputSchema"]),
            )
        return known[1]

    # -- calls -----------------------------------------------------------

    def _call(self, request: RequestContext, params: dict[str, Any]) -> dict[str, Any]:
        name = params.get("name")
        arguments = params.get("arguments")
        if not isinstance(name, str):
            raise RpcError(jsonrpc.INVALID_PARAMS, 'Invalid params: "name" must be a string')
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            raise RpcError(jsonrpc.INVALID_PARAMS, 'Invalid params: "arguments" must be an object')
        self.registry.refresh()
        entry = self.registry.get("tool", name)
        if entry is None:
            raise RpcError(jsonrpc.INVALID_PARAMS, self._unknown(name))
        started = time.monotonic()
        try:
            self._rate.check(request.principal)
            arguments = check_arguments(entry, arguments, repair=self.repair)
            result = entry.target.serve(arguments, request)
            check_result(entry, result)
        except ToolError as exc:
            if isinstance(exc, CannotAsk) and request.modern:
                raise  # the protocol has an error of its own for this
            result = content.error_result(str(exc))
        milliseconds = round((time.monotonic() - started) * 1000, 1)
        failed = bool(result.get("isError"))
        _log.debug("%s %s in %.1f ms", name, "failed" if failed else "done", milliseconds)
        if self._server is not None:
            self._server.emit("tool", {"name": name, "failed": failed, "ms": milliseconds})
        return content.finish(result, request.protocol_version, self.max_text)

    def _unknown(self, name: str) -> str:
        from difflib import get_close_matches

        names = [entry.key for entry in self.registry.entries("tool")]
        similar = get_close_matches(name, names, n=1)
        return f"Unknown tool: {name}" + (f". Did you mean {similar[0]}?" if similar else "")


class _Rate:
    """Lets each client make a number of calls per minute, with small bursts."""

    def __init__(self, per_minute: int) -> None:
        self._interval = 60 / per_minute if per_minute else 0.0
        self._burst = max(5.0, per_minute / 4)
        self._lock = threading.Lock()
        self._clients: dict[str, Throttle] = {}

    def check(self, client: str) -> None:
        if not self._interval:
            return
        with self._lock:
            throttle = self._clients.get(client)
            if throttle is None:
                self._forget_idle()
                throttle = self._clients[client] = Throttle(self._interval, self._burst)
            if throttle.allows():
                return
            seconds = max(1, round(throttle.wait))
        raise ToolError(
            f"Too many tool calls in a short time. Wait {seconds} seconds, or answer with what "
            "you know."
        )

    def _forget_idle(self) -> None:
        if len(self._clients) >= 100:
            for client, throttle in list(self._clients.items()):
                if throttle.is_unused:
                    del self._clients[client]
