"""Tells handlers, apps and clients what has happened, while a server runs.

A handler gets one event after the other. Each time that is a request of its own,
like those of clients, so it is held back while the server starts again, it has a
time limit, and it ends when the server stops. The threads for this are not those
for tools, so nobody has to wait for a handler.

The log remembers how far each handler has come (see :mod:`.journal`). It gets
every event at most once, whatever happens to the process.
"""

from __future__ import annotations

import os
import threading
import time

from .. import log
from ..errors import InputRequired, RpcError, ToolError, Unavailable
from ..kit.inline import Shelf
from ..protocol import jsonrpc, versions
from ..server import inner
from ..server.connection import Connection
from ..server.pool import BACKGROUND
from ..transport.base import Sink
from .event import check_pattern, matches
from .handler import KIND, params_for
from .journal import KEPT_EVENTS, EventLog

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable
    from typing import Any

    from ..background.lock import Lock
    from ..registry.registry import Entry, Registry
    from ..registry.watch import Watcher
    from ..resources.feature import Resources
    from ..server.context import RequestContext
    from ..server.core import Server
    from ..server.inner import InnerRequest
    from .event import Event
    from .shared import SharedEvents

    Listener = Callable[[Event], object]

_log = log.get("events")

#: Events whose handlers send events, whose handlers send events, and so on.
MAX_DEPTH = 8
#: When to try again if the server has too much to do.
_RETRY_SECONDS = 1.0
#: The log of the server knows fewer levels than the protocol.
_LEVELS = {"debug": "debug", "info": "info", "notice": "info", "warning": "warning"}


class _State:
    """How far a handler has come."""

    __slots__ = ("is_absent", "is_busy", "looked", "name", "seen", "since")

    def __init__(self, name: str, seen: int) -> None:
        self.name = name
        #: The last event that it was called for, according to the log.
        self.seen = seen
        #: Up to here, there was nothing else for it.
        self.looked = seen
        self.is_busy = False
        #: Whether it was withdrawn or switched off.
        self.is_absent = False
        #: When the user has switched it on again.
        self.since = 0.0


class _Run(Sink):
    """One event for one handler, and where the messages about it go."""

    def __init__(self, bus: EventBus, state: _State, event: Event, connection: Connection) -> None:
        self._bus = bus
        self.state = state
        self.event = event
        self.connection = connection

    def send(self, payload: bytes, kind: str, *, early: bool = False, **_: object) -> bool:
        if kind == jsonrpc.RESPONSE:
            self._bus._finished(self, is_refused=early)
        else:
            params = jsonrpc.decode(payload).get("params", {})
            if "data" in params:  # what the handler wants to be written down
                write = getattr(_log, _LEVELS.get(params["level"], "error"))
                write("%s: %s", self.state.name, params["data"])
        return True

    def abandon(self) -> None:
        self._bus._finished(self, is_refused=False)


class _Subscription:
    __slots__ = ("last", "listener", "patterns")

    def __init__(self, listener: Listener, patterns: tuple[str, ...], last: int | None) -> None:
        self.listener = listener
        self.patterns = patterns
        #: The last event it was told about. None if it begins with the server.
        self.last = last


class EventBus:
    """The part of a server that passes on what happens.

    ``folder`` is where events are kept, so that other programs can send and read
    them. ``timeout`` applies to the application's own handlers that do not set
    one, and ``keep`` is how many events are kept.
    """

    name = "events"

    def __init__(
        self,
        registry: Registry,
        folder: str | None = None,
        *,
        timeout: float | None = 30.0,
        keep: int = KEPT_EVENTS,
        data_dir: str = "",
        resources: Resources | None = None,
    ) -> None:
        self.log = EventLog(folder, keep=keep)
        self.registry = registry
        self._shelf = Shelf(registry, "events", seconds=timeout)
        self._shelf.data_dir = data_dir
        #: Set for programs that only want to have a look. Events wait for the
        #: next server then.
        self.is_passive = False
        #: Where events can be shared with clients.
        self.resources = resources
        self._server: Server | None = None
        self._cond = threading.Condition()
        self._is_running = False
        #: Another object after every start, so that what is left over from the
        #: time before can be told from what is new.
        self._era = object()
        self._is_looking = False  # or soon will be
        self._looks_again = False
        #: How many events the server was too busy for. They are tried again soon.
        self._postponed = 0
        self._newest = 0
        self._meeting = threading.Lock()
        self._states: dict[str, _State] = {}
        self._runs: dict[Connection, _Run] = {}
        self._subscriptions: list[_Subscription] = []
        self._shared: SharedEvents | None = None
        self._watch_lock = threading.Lock()
        self._watcher: Watcher | None = None
        self._turn: Lock | None = None

    # -- for applications ------------------------------------------------

    def emit(self, name: str, data: dict[str, Any] | None = None, /, **more: Any) -> Event:
        """Tell everybody that something has happened::

        app.events.emit("lamp.on", room="kitchen")
        """
        source = "" if self._server is None else self._server.name
        return self.log.emit(name, {**(data or {}), **more}, source=source)

    def add(self, *things: Any) -> None:
        """Offer handlers: functions that are marked with ``@on``."""
        self._shelf.add(*things)

    def remove(self, *names: str) -> bool:
        """Withdraw handlers that were added with :meth:`add`. False if there were none."""
        return self._shelf.remove((KIND, name) for name in names) > 0

    def listen(
        self, listener: Listener, *patterns: str, last: int | None = None
    ) -> Callable[[], None]:
        """Call ``listener(event)`` for everything that happens. Returns a remover.

        ``patterns`` are the names of the events, such as ``lamp.*``, and all of
        them if there are none. It begins after the event with the number ``last``.
        Otherwise it begins now, or when the server starts. The listener runs on a
        thread of the server and must be quick. In contrast to a handler, nobody
        remembers how far it has come.
        """
        for pattern in patterns:
            check_pattern(pattern)
        if last is not None:
            last = self.log.known(last)
        elif self._is_running:
            last = self.log.last_id()
        subscription = _Subscription(listener, patterns, last)
        self._subscriptions.append(subscription)
        self._follow_news()
        self.wake()

        def remove() -> None:
            if subscription in self._subscriptions:
                self._subscriptions.remove(subscription)
                self._follow_news()

        return remove

    def share(self, *patterns: str) -> None:
        """Let clients see these events, or all, under ``events://recent``.

        They can also subscribe to that address.
        """
        from .shared import SharedEvents

        assert self.resources is not None
        self.unshare()
        self._shared = shared = SharedEvents(self, patterns or ("*",))
        self.resources.add(*shared.resources())
        shared.begin()

    def unshare(self) -> None:
        """Clients cannot see any events any more."""
        shared, self._shared = self._shared, None
        if shared is not None and self.resources is not None:
            shared.end()
            self.resources.remove(*(resource.uri for resource in shared.resources()))

    def wait(self, seconds: float | None = None) -> bool:
        """Wait until everything was dealt with that has happened so far.

        Returns False if that takes longer than ``seconds``.
        """
        self.wake()  # there may be something new from another program

        def is_done() -> bool:
            is_at_work = self._is_looking or self._runs or self._postponed
            return not (self._is_running and is_at_work)

        with self._cond:
            return self._cond.wait_for(is_done, seconds)

    # -- as a part of a server --------------------------------------------

    def install(self, server: Server) -> None:
        self._server = server
        server.method(inner.HANDLE_EVENT, self._handle, lane=BACKGROUND, eras=(versions.MODERN,))
        server.offers[inner.EVENT] = self._use
        server.observe(self._server_event)
        self.registry.on_change(self._registry_changed)
        self.log.on_news(self.wake)

    def capabilities(self, era: str) -> dict[str, Any]:
        return {}

    def start(self) -> None:
        self._newest = self.log.last_id()
        for subscription in self._subscriptions:
            if subscription.last is None:
                subscription.last = self._newest
        with self._cond:
            self._is_running = True
            self._is_looking = self._looks_again = False
            self._postponed = 0
            self._era = object()
            self._states = {}
        self._shelf.publish()
        self._meet_handlers()
        self._follow_news()
        self.wake()  # perhaps something has happened while there was no server

    def stop(self) -> None:
        with self._cond:
            self._is_running = False
            self._era = object()
            runs = list(self._runs.values())
            self._runs.clear()
            self._cond.notify_all()
        self._follow_news()
        for run in runs:
            run.connection.close("the server stopped")
        turn, self._turn = self._turn, None
        if turn is not None:
            turn.release()
            self.log.tell()  # another server of this home may take over
        if self.log.persistent:
            self.log.close()

    def _server_event(self, event: str, data: dict[str, Any]) -> None:
        if event == "power" and self._is_running:
            self.emit("hallway.power", data)

    def _registry_changed(self, groups: set[str]) -> None:
        if "handlers" in groups and self._is_running:
            self._meet_handlers()
            self._follow_news()
            self.wake()

    def _follow_news(self) -> None:
        """Hear about the events of other programs as long as somebody may want them."""
        server = self._server
        unneeded = None
        with self._watch_lock:
            wanted = (
                self._is_running
                and self.log.persistent
                and server is not None
                and (
                    bool(self._subscriptions)
                    or bool(self.registry.entries(KIND))
                    or bool(self.registry.switched_off(KIND))  # and soon on again
                    # A plugin with a handler may appear at any time. A server that
                    # belongs to a single client finds it when that uses something.
                    or any(transport.name != "stdio" for transport in server.transports)
                )
            )
            if not wanted:
                unneeded, self._watcher = self._watcher, None
            elif self._watcher is None:
                assert server is not None
                self._watcher = self.log.watch(server.reactor, self.wake)
        if unneeded is not None:
            unneeded.stop()

    # -- sending on behalf of others -------------------------------------

    def _use(self, request: InnerRequest, name: str, data: dict[str, Any]) -> dict[str, Any]:
        """``ctx.emit`` of a tool or of a handler."""
        if request.harmless:
            raise ToolError(
                f"{name} was not sent, because it may lead to changes, and whoever sends it says "
                "that it only reads"
            )
        depth = 0
        if request.method == inner.HANDLE_EVENT:
            depth = request.params["event"][-1] + 1
        if depth > MAX_DEPTH:
            raise ToolError(
                f"{name} was not sent, because {MAX_DEPTH} events in a row have led to it. "
                "Probably a handler sends an event that it handles itself"
            )
        return {"id": self.log.emit(name, data, source=request.by, depth=depth).id}

    # -- looking at what has happened ------------------------------------

    def wake(self) -> None:
        """Look at what has happened, soon and on another thread. May be called from any."""
        with self._cond:
            era = self._begin_to_look()
        self._submit(era)

    def _begin_to_look(self) -> object | None:
        """Returns what :meth:`_submit` needs. Lock held.

        That is None if another thread is at it, which will look once more then.
        """
        self._looks_again = True
        if self._is_looking or not self._is_running:
            return None
        self._is_looking = True
        return self._era

    def _submit(self, era: object | None) -> None:
        assert self._server is not None
        if era is self._era and not self._server.pool.submit(lambda: self._look(era)):
            timer = threading.Timer(_RETRY_SECONDS, self._submit, (era,))
            timer.daemon = True
            timer.start()

    def _look(self, era: object) -> None:
        while True:
            with self._cond:
                if era is not self._era:
                    return  # the server has stopped in the meantime
                if not self._looks_again:
                    self._is_looking = False
                    self._cond.notify_all()
                    return
                self._looks_again = False
            try:
                self._pass_on()
            except Exception:
                if era is self._era:
                    _log.exception("events could not be passed on")

    def _pass_on(self) -> None:
        self._notice_switches()
        newest = self.log.last_id()
        if newest < self._newest:
            # The file was damaged, and there is a new one.
            for subscription in self._subscriptions:
                subscription.last = 0
            self._states = {}
            self._meet_handlers()
        self._newest = newest
        for subscription in list(self._subscriptions):
            self._tell(subscription, newest)
        for entry in () if self.is_passive else self.registry.entries(KIND):
            state = self._states.get(entry.key)
            if state is not None and not state.is_busy and state.looked < newest:
                self._advance(state, entry, newest)

    def _tell(self, subscription: _Subscription, newest: int) -> None:
        while subscription.last is not None and subscription.last < newest:
            events = self.log.after(subscription.last, subscription.patterns)
            for event in events:
                if subscription not in self._subscriptions:
                    return
                subscription.last = event.id
                try:
                    subscription.listener(event)
                except Exception:
                    _log.exception("a listener failed")
            if not events:
                subscription.last = newest

    # -- handlers --------------------------------------------------------

    def _meet_handlers(self) -> None:
        """Find out where the handlers have stopped, and where new ones begin."""
        with self._meeting:
            entries = {entry.key: entry for entry in self.registry.entries(KIND)}
            for name, entry in entries.items():
                state = self._states.get(name)
                since = self._switched_on(name)
                # What has happened while it was off or away was not meant for it. This server
                # may notice much later that it is there again.
                least = self.log.last_before(since) if since else 0
                if state is None:
                    seen = self.log.add_handler(name, self._beginning(entry), least)
                    state = self._states[name] = _State(name, seen)
                elif state.is_absent or since != state.since:
                    if since == state.since:
                        least = self._beginning(entry)
                    state.seen = state.looked = self.log.add_handler(name, least, least)
                state.since = since
            for name, state in self._states.items():
                state.is_absent = name not in entries

    def _notice_switches(self) -> None:
        """Ask the registry what is new.

        It says nothing about a handler that was switched off and on again since the last
        time, because the handler is there as before.
        """
        self.registry.refresh()
        if any(s.since != self._switched_on(s.name) for s in list(self._states.values())):
            self._meet_handlers()

    def _switched_on(self, name: str) -> float:
        return self.registry.enabled_since(KIND, name)

    def _beginning(self, entry: Entry) -> int:
        """The last event that is none of the business of a new handler."""
        if _is_plugin(entry):
            try:
                # An event counts if it was sent right after the plugin was saved,
                # although the server may not know the plugin yet.
                return self.log.last_before(os.stat(entry.source).st_ctime)
            except OSError:
                pass
        return self.log.last_id()

    def _has_turn(self) -> bool:
        """Whether it is this server that calls the handlers of the plugins.

        Several servers can have the same home, and so the same plugins. One of
        them does it, until it ends. Then the next one takes over.
        """
        if self._turn is None:
            folder = self.log.folder
            if folder is None or not self.log.persistent:
                return True
            from ..background.lock import Lock

            turn = Lock(os.path.join(folder, "lock"))
            if not turn.acquire():
                return False
            self._turn = turn
        return True

    def _advance(self, state: _State, entry: Entry, newest: int) -> None:
        """Give a handler its next event."""
        max_age = entry.extra.get("max_age")
        since = 0.0 if max_age is None else time.time() - max_age
        found = self.log.after(state.looked, entry.definition["events"], limit=1, since=since)
        if not found:
            state.looked = newest
            return
        if _is_plugin(entry) and not self._has_turn():
            return
        assert self._server is not None
        [event] = found
        connection = Connection(
            self._server,
            name=self.name,
            principal=self.name,
            allow_legacy=False,
            stateless=True,
        )
        run = _Run(self, state, event, connection)
        with self._cond:
            if not self._is_running:
                connection.close()
                return
            state.is_busy = True
            self._runs[connection] = run
        meta = {
            versions.META_PROTOCOL_VERSION: versions.LATEST_MODERN,
            versions.META_CLIENT_CAPABILITIES: {},
            versions.META_LOG_LEVEL: "debug",
        }
        params = {"name": state.name, "event": event.pack(), "_meta": meta}
        connection.handle_request(jsonrpc.request(1, inner.HANDLE_EVENT, params), run)

    def _finished(self, run: _Run, *, is_refused: bool) -> None:
        """A handler can have its next event. Must not wait for anything."""
        with self._cond:
            if self._runs.pop(run.connection, None) is None:
                return
            run.state.is_busy = False
            # Whoever waits must not think for a moment that this was the last event.
            era = self._era if is_refused else self._begin_to_look()
            self._postponed += is_refused
        run.connection.close("done")
        if is_refused:  # nothing is lost, because the log does not know about it yet
            timer = threading.Timer(_RETRY_SECONDS, self._try_again, (era,))
            timer.daemon = True
            timer.start()
        else:
            self._submit(era)

    def _try_again(self, era: object) -> None:
        with self._cond:
            if era is not self._era:
                return
            self._postponed -= 1
            next_era = self._begin_to_look()
        self._submit(next_era)

    def _handle(self, request: RequestContext, params: dict[str, Any]) -> dict[str, Any]:
        """Call a handler. The last moment before it is the one that counts."""
        run = self._runs.get(request.connection)
        if run is None:  # nobody else may ask for this
            raise RpcError(jsonrpc.METHOD_NOT_FOUND, f"Method not found: {request.method}")
        state, event = run.state, run.event
        self._notice_switches()
        entry = self.registry.get(KIND, state.name)
        if entry is None or event.id <= state.seen:  # it was switched off just now
            return {}
        if not self.log.claim(state.name, state.seen, event.id):
            # Another process has dealt with it, or the file is a new one.
            state.seen = state.looked = self.log.add_handler(state.name, event.id - 1)
            return {}
        state.seen = state.looked = event.id
        started = time.monotonic()
        problem = self._carry_out(entry, event, request)
        milliseconds = round((time.monotonic() - started) * 1000, 1)
        if problem is None:
            _log.debug("%s has handled %s in %.1f ms", entry.key, event.name, milliseconds)
        else:
            _log.warning("%s failed for %s: %s", entry.key, event.name, problem)
            self.log.note_failure(entry.key, problem)
        assert self._server is not None
        found = {"name": entry.key, "event": event.name, "failed": problem is not None}
        self._server.emit("handler", {**found, "ms": milliseconds})
        return {}

    def _carry_out(self, entry: Entry, event: Event, request: RequestContext) -> str | None:
        """Returns what went wrong, if anything did."""
        try:
            try:
                entry.target.serve(params_for(entry, event), request)
            except Unavailable:
                # The plugin has just changed. Take the new version.
                self.registry.refresh(force=True)
                current = self.registry.get(KIND, entry.key)
                if current is None or not matches(current.definition["events"], event.name):
                    return None
                current.target.serve(params_for(current, event), request)
        except (ToolError, Unavailable) as exc:
            return str(exc)
        except RpcError as exc:
            return exc.message
        except InputRequired:
            return "It has a question, but there is nobody who could answer it."
        return None


def _is_plugin(entry: Entry) -> bool:
    """Whether it comes from the home, so that other servers know it as well."""
    return os.path.isabs(entry.source) or bool(entry.extra.get("from_home"))
