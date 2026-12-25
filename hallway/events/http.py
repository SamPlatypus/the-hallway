"""Events for apps that do not speak MCP, at ``/api/events``.

================================  =================================================
``POST /api/events/NAME``         Send one. The body holds its data
``GET /api/events``               The last ones
``GET /api/events?after=NUMBER``  Those after the one with this number
================================  =================================================

``name=lamp.*,door.open`` chooses some, and ``limit`` says how many at most. With
``wait=SECONDS``, the answer comes as soon as something happens. An app that
accepts ``text/event-stream`` gets every event at once, and after an interruption
those that it has missed.
"""

from __future__ import annotations

import threading

from .. import log
from ..errors import ToolError
from ..protocol import jsonrpc
from ..transport.http1 import HttpError
from ..transport.rest import arguments_of, query_of, reply
from .event import check_pattern

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable
    from typing import Any

    from ..transport.http import Exchange
    from ..transport.rest import RestApi
    from .bus import EventBus
    from .event import Event

_log = log.get("http")

_STREAM = "text/event-stream"
_MAX_EVENTS = 1000
#: Whoever waits for longer is asked to come again.
_MAX_WAIT_SECONDS = 300


class EventApi:
    """Lets apps send and receive events over HTTP."""

    def __init__(self, bus: EventBus) -> None:
        self._bus = bus

    def install(self, api: RestApi) -> None:
        api.routes["POST", "events"] = self._send
        api.routes["GET", "events"] = self._receive

    def _send(self, exchange: Exchange, name: str) -> None:
        if not name:
            raise HttpError(400, "say which event has happened, such as /api/events/lamp.on")
        data = arguments_of(exchange)

        def work() -> None:
            reply(exchange, {"id": self._bus.log.emit(name, data, source="http").id})

        _later(exchange, work)

    def _receive(self, exchange: Exchange, name: str) -> None:
        query = query_of(exchange)
        names = (name or query.get("name", "")).split(",")
        patterns = tuple(pattern.strip() for pattern in names if pattern.strip())
        try:
            for pattern in patterns:
                check_pattern(pattern)
        except ToolError as exc:
            raise HttpError(400, str(exc)) from None
        headers = exchange.request.headers
        after = _number(headers.get("last-event-id") or query.get("after"), "after")
        limit = _number(query.get("limit"), "limit", 1, _MAX_EVENTS) or 20
        if _STREAM in headers.get("accept", ""):
            exchange.start_stream()
            _later(exchange, lambda: self._stream(exchange, patterns, after))
            return
        wait = _number(query.get("wait"), "wait") or 0
        _later(exchange, lambda: self._answer(exchange, patterns, after, limit, wait))

    def _stream(self, exchange: Exchange, patterns: tuple[str, ...], after: int | None) -> None:
        def listener(event: Event) -> None:
            data = jsonrpc.encode(event.to_dict())
            if not exchange.write(b"id: %d\ndata: %s\n\n" % (event.id, data), droppable=True):
                # The app does not keep up. It can come back and continue here.
                exchange.finish()

        self._listen(exchange, listener, patterns, after)

    def _answer(
        self,
        exchange: Exchange,
        patterns: tuple[str, ...],
        after: int | None,
        limit: int,
        wait: int,
    ) -> None:
        journal = self._bus.log
        last = journal.last_id() if after is None else journal.known(after)
        found: list[Event] = []
        if after is not None:
            found = journal.after(last, patterns, limit=limit)
        elif not wait:
            found = journal.recent(*patterns, limit=limit)
        if found or not wait:
            _show(exchange, found, last)
            return
        lock = threading.Lock()
        answered = False

        def answer(*events: Event) -> None:
            nonlocal answered
            with lock:
                if answered:
                    return
                answered = True
            _show(exchange, list(events), last)

        self._listen(exchange, answer, patterns, last)
        seconds = min(wait, _MAX_WAIT_SECONDS)
        exchange.reactor.call(lambda: exchange.reactor.later(seconds, answer))

    def _listen(
        self,
        exchange: Exchange,
        listener: Callable[[Event], None],
        patterns: tuple[str, ...],
        after: int | None,
    ) -> None:
        remove = self._bus.listen(listener, *patterns, last=after)

        def attach() -> None:
            if exchange.done:  # the app has hung up in the meantime
                remove()
            else:
                exchange.on_close = remove

        exchange.reactor.call(attach)


def _show(exchange: Exchange, events: list[Event], last: int) -> None:
    shown = [event.to_dict() for event in events]
    reply(exchange, {"events": shown, "last": events[-1].id if events else last})


def _later(exchange: Exchange, work: Callable[[], None]) -> None:
    """Do something on another thread than that of the network, because it may take a moment."""

    def task() -> None:
        try:
            work()
        except ToolError as exc:
            exchange.reactor.call(exchange.reply_error, HttpError(400, str(exc)))
        except Exception:
            _log.exception("an event could not be sent or read")
            exchange.reactor.call(exchange.reply_error, HttpError(500, "it did not work"))

    if not exchange.server.pool.submit(task):
        raise HttpError(503, "the server has too much to do")


def _number(text: Any, name: str, least: int = 0, most: int = 1 << 62) -> int | None:
    if text in (None, ""):
        return None
    if not str(text).isdecimal() or not least <= int(text) <= most:
        raise HttpError(400, f"{name} must be a whole number")
    return int(text)
