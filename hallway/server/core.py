"""The server: a table of methods, a pool to run them, and a life cycle."""

from __future__ import annotations

import os
import threading
import time

from .. import __version__, log
from ..errors import (
    CannotAsk,
    ConfigError,
    InputRequired,
    LifecycleError,
    RequestCancelled,
    RpcError,
    TransportError,
)
from ..kit.coroutines import Coroutines
from ..protocol import jsonrpc, versions
from . import lifecycle
from .connection import LegacySession, busy
from .pool import BACKGROUND, HEAVY, LIGHT, WorkerPool
from .subscriptions import PENDING, Hub

TYPE_CHECKING = False
if TYPE_CHECKING:
    from asyncio import AbstractEventLoop
    from collections.abc import Callable, Iterable
    from typing import Any

    from ..device.governor import Governor
    from ..transport.base import Transport
    from ..transport.reactor import Reactor
    from .connection import Connection
    from .context import RequestContext
    from .inner import Offer
    from .interact import Owner

    Handler = Callable[[RequestContext, dict[str, Any]], dict[str, Any]]
    Observer = Callable[[str, dict[str, Any]], object]

_log = log.get("server")

# Where a handler runs. Inline handlers may also run while the server starts or
# restarts, so they must neither block nor rely on a feature that was started.
INLINE = "inline"  # on the thread that read the message
# The others run in the pool: short work such as listing, work that takes longer
# such as tool calls, and what nobody waits for. The last two are limited.

BOTH_ERAS = frozenset({versions.MODERN, versions.LEGACY})


class Limits:
    """Bounds that keep a server small. The defaults suit a phone."""

    __slots__ = (
        "background_threads",
        "client_reply_seconds",
        "drain_seconds",
        "heavy_threads",
        "idle_thread_seconds",
        "input_ttl",
        "light_threads",
        "max_in_flight",
        "max_message_bytes",
        "max_queue",
        "progress_interval",
    )

    def __init__(
        self,
        *,
        max_message_bytes: int = 4 * 1024 * 1024,
        max_in_flight: int = 64,
        max_queue: int = 64,
        light_threads: int = 2,
        heavy_threads: int = 2,
        background_threads: int = 2,
        idle_thread_seconds: float = 15.0,
        drain_seconds: float = 5.0,
        client_reply_seconds: float = 300.0,
        input_ttl: float = 900.0,
        progress_interval: float = 0.1,
    ) -> None:
        #: Largest message accepted from a client.
        self.max_message_bytes = max_message_bytes
        #: Unfinished requests per connection, including open subscriptions.
        self.max_in_flight = max_in_flight
        #: Requests waiting for a free thread, per lane.
        self.max_queue = max_queue
        self.light_threads = light_threads
        #: Tool calls that may run at the same time.
        self.heavy_threads = heavy_threads
        #: Handlers of events that may run at the same time.
        self.background_threads = background_threads
        self.idle_thread_seconds = idle_thread_seconds
        #: How long a stop or restart waits for running requests.
        self.drain_seconds = drain_seconds
        #: How long a legacy client may take to answer a question.
        self.client_reply_seconds = client_reply_seconds
        #: How long the answer to ``input_required`` stays acceptable.
        self.input_ttl = input_ttl
        #: Average time between two progress messages of one request. A few may
        #: follow each other more closely.
        self.progress_interval = progress_interval
        for name in self.__slots__:
            if getattr(self, name) < 0:
                raise ConfigError(f"{name} must not be negative")


class MethodSpec:
    __slots__ = ("eras", "handler", "lane", "name")

    def __init__(self, name: str, handler: Handler, lane: str, eras: frozenset[str]) -> None:
        self.name = name
        self.handler = handler
        self.lane = lane
        self.eras = eras


class Feature:
    """A part of a server that adds methods: tools, resources, prompts, ...

    Subclass it, or pass any object with the same methods to
    :meth:`Server.mount`.
    """

    name = "feature"

    def install(self, server: Server) -> None:
        """Register methods. Called once, before the server starts."""

    def capabilities(self, era: str) -> dict[str, Any]:
        """What this feature adds to the server capabilities."""
        return {}

    def start(self) -> None:
        """Acquire resources. Called on every start and restart."""

    def stop(self) -> None:
        """Release what :meth:`start` acquired."""


# The gate decides what happens to requests while the server is not running.
_OPEN = "open"
_HOLD = "hold"
_SHUT = "shut"


class Server:
    """An MCP server.

    It does nothing by itself: mount features, add transports, then call
    :meth:`run` (which blocks and handles signals) or :meth:`start` and
    :meth:`stop` (to embed it in an application).
    """

    def __init__(
        self,
        name: str = "hallway",
        version: str = __version__,
        *,
        title: str | None = None,
        description: str | None = None,
        instructions: str | Callable[[], str | None] | None = None,
        limits: Limits | None = None,
        secret: bytes | Callable[[], bytes] | None = None,
        identity: str | Callable[[], str] | None = None,
    ) -> None:
        self.name = name
        self.version = version
        self.title = title
        self.description = description
        self.instructions = instructions
        self.limits = limits or Limits()
        self.lifecycle = lifecycle.Lifecycle()
        self.hub = Hub()
        self.methods: dict[str, MethodSpec] = {}
        self.features: list[Any] = []
        self.transports: list[Transport] = []
        #: What went wrong with transports that the server can do without.
        self.transport_problems: dict[Transport, str] = {}
        self._optional: set[Transport] = set()
        self.connections: set[Connection] = set()
        self.pool = WorkerPool(
            light=self.limits.light_threads,
            heavy=self.limits.heavy_threads,
            background=self.limits.background_threads,
            max_queue=self.limits.max_queue,
            idle_seconds=self.limits.idle_thread_seconds,
        )
        #: Set by the tool system: maps a tool name to its ``x-mcp-header``
        #: parameters, so that HTTP can check the headers that mirror them.
        self.param_headers: Callable[[str], dict[str, tuple[str, ...]]] | None = None
        #: What tools, resources and prompts can use of each other. See
        #: :mod:`hallway.server.inner`.
        self.offers: dict[str, Offer] = {}
        #: Runs the ``async`` functions of the application.
        self.coroutines = Coroutines()
        #: Watches battery and memory, if it was mounted.
        self.governor: Governor | None = None
        #: Answers what a client cannot ask its user. See :mod:`.interact`.
        self.owner: Owner | None = None
        self._secret = secret
        self._identity = identity
        self._is_known = identity is not None
        self._reactor: Reactor | None = None
        self._control = threading.RLock()
        self._cond = threading.Condition()
        self._running: set[RequestContext] = set()
        self._gate = _HOLD
        self._held: list[RequestContext] = []
        self._observers: list[Observer] = []
        self._stop_reason: str | None = None
        self._started_at: float | None = None
        self._install_core_methods()

    # -- composition -----------------------------------------------------

    def method(
        self,
        name: str,
        handler: Handler,
        *,
        lane: str = LIGHT,
        eras: Iterable[str] = BOTH_ERAS,
    ) -> None:
        """Register the handler for a JSON-RPC method."""
        if lane not in (INLINE, LIGHT, HEAVY, BACKGROUND):
            raise ConfigError(f"unknown lane {lane!r}")
        if name in self.methods:
            raise ConfigError(f"method {name} is already registered")
        self.methods[name] = MethodSpec(name, handler, lane, frozenset(eras))

    def mount(self, feature: Any) -> Any:
        """Add a feature. Returns it, for convenience."""
        if self.state not in (lifecycle.CREATED, lifecycle.STOPPED):
            raise LifecycleError("features must be mounted before the server starts")
        feature.install(self)
        self.features.append(feature)
        return feature

    def add_transport(self, transport: Any, *, required: bool = True) -> Any:
        """Add a way for clients to connect. Returns it, for convenience.

        If it is not ``required``, the server starts without it when it does not
        work, for example because another app uses the port.
        """
        if self.state not in (lifecycle.CREATED, lifecycle.STOPPED):
            raise LifecycleError("transports must be added before the server starts")
        self.transports.append(transport)
        if not required:
            self._optional.add(transport)
        return transport

    @property
    def open_transports(self) -> list[Transport]:
        """The transports that work."""
        return [each for each in self.transports if each not in self.transport_problems]

    def observe(self, observer: Observer) -> Callable[[], None]:
        """Call ``observer(event, data)`` for server events. Returns a remover.

        Events are ``"state"``, ``"request"`` (one has finished), those of the
        features such as ``"tool"`` and ``"handler"`` (one was called), and
        ``"power"`` (energy or memory is saved from now on, or not any more).
        Observers run on server threads and must be quick. What happens outside of
        the server is a matter for :meth:`~hallway.events.bus.EventBus.listen`.
        """
        self._observers.append(observer)

        def remove() -> None:
            if observer in self._observers:
                self._observers.remove(observer)

        return remove

    def emit(self, event: str, data: dict[str, Any]) -> None:
        for observer in list(self._observers):
            try:
                observer(event, data)
            except Exception:
                _log.exception("an observer failed")

    # -- description -----------------------------------------------------

    def info(self, protocol_version: str = versions.LATEST_MODERN) -> dict[str, Any]:
        """The ``serverInfo`` object, limited to what that version defines."""
        info: dict[str, Any] = {"name": self.name, "version": self.version}
        if self.title and versions.at_least(protocol_version, "2025-06-18"):
            info["title"] = self.title
        if self.description and versions.at_least(protocol_version, "2025-11-25"):
            info["description"] = self.description
        return info

    def capabilities(self, era: str) -> dict[str, Any]:
        merged: dict[str, Any] = {"logging": {}}
        for feature in self.features:
            for key, value in feature.capabilities(era).items():
                if isinstance(value, dict) and isinstance(merged.get(key), dict):
                    merged[key] = {**merged[key], **value}
                else:
                    merged[key] = value
        return merged

    def current_instructions(self) -> str | None:
        if callable(self.instructions):
            return self.instructions()
        return self.instructions

    def secret(self) -> bytes:
        """The key that protects ``requestState``.

        Random unless one was given, or a function that knows one. Only with a
        lasting key can clients go on after the server was replaced by another.
        """
        if self._secret is None:
            self._secret = os.urandom(32)
        elif callable(self._secret):
            self._secret = self._secret()
        return self._secret

    def identity(self) -> str:
        """Distinguishes this server from all others, whatever they are called.

        Random unless one was given, or a function that knows one.
        """
        if self._identity is None:
            self._identity = os.urandom(8).hex()
        elif callable(self._identity):
            self._identity = self._identity()
        return self._identity

    def _own_meta(self) -> dict[str, Any]:
        """The identity, if others can meet this very server in more than one way.

        They keep it with everything that comes from here. So a program that is
        another one each time it is started should not mention it.
        """
        if self._is_known or any(transport.endpoint() for transport in self.transports):
            return {"_meta": {versions.META_ID: self.identity()}}
        return {}

    @property
    def reactor(self) -> Reactor:
        """The I/O loop that all socket transports of this server share."""
        if self._reactor is None:
            from ..transport.reactor import Reactor

            self._reactor = Reactor()
        return self._reactor

    def status(self) -> dict[str, Any]:
        """A snapshot for monitoring."""
        with self._cond:
            running = [ctx for ctx in self._running if not ctx.long_lived]
            listening = len(self._running) - len(running)
        up = time.monotonic() - self._started_at if self._started_at is not None else 0.0
        return {
            "state": self.state,
            "uptime_seconds": round(up, 1),
            "connections": len(self.connections),
            "requests_running": len(running),
            "subscriptions": listening,
            "pool": self.pool.stats(),
            "transports": [lifecycle.describe(t) for t in self.open_transports],
        }

    # -- life cycle ------------------------------------------------------

    @property
    def state(self) -> str:
        return self.lifecycle.state

    def start(self, loop: AbstractEventLoop | None = None) -> None:
        """Start everything. If a part fails, the rest is stopped again.

        ``loop`` runs the ``async`` functions of the application. It has to run in
        another thread. Without it, there is one of our own if it is needed.
        """
        with self._control:
            self.lifecycle.advance(lifecycle.STARTING)
            self.coroutines.use(loop)
            self._stop_reason = None
            self._gate = _HOLD
            started: list[Any] = []
            try:
                self.pool.open()
                started = lifecycle.start_all(self.features, lambda f: f.start())
                self.transport_problems = {}
                lifecycle.start_all(self.transports, self._start_transport)
            except BaseException as exc:
                lifecycle.stop_all(started)
                self.pool.close()
                self.coroutines.close()
                self._shut_gate("The server failed to start")
                self.lifecycle.advance(lifecycle.FAILED, exc)
                raise
            self._started_at = time.monotonic()
            self.lifecycle.advance(lifecycle.RUNNING)
            self._open_gate()
        self.emit("state", {"state": lifecycle.RUNNING})

    def _start_transport(self, transport: Transport) -> None:
        try:
            transport.start(self)
        except TransportError as exc:
            if transport not in self._optional:
                raise
            _log.warning("%s. The server works without it", exc)
            self.transport_problems[transport] = str(exc)

    def stop(self, reason: str = "stopped", *, grace: float | None = None) -> None:
        """Finish running requests, then stop. Safe to call more than once."""
        self.coroutines.require_another_thread("stop")
        with self._control:
            if self.state != lifecycle.RUNNING:
                return
            self._stop_reason = self._stop_reason or reason
            _log.debug("stopping: %s", reason)
            self.lifecycle.advance(lifecycle.DRAINING)
            for transport in self.open_transports:
                self._quietly(transport.stop_accepting)
            self._shut_gate(jsonrpc.NOT_BEGUN)
            self.hub.close_all()
            self._drain(self.limits.drain_seconds if grace is None else grace)
            lifecycle.stop_all(self.open_transports)
            for connection in list(self.connections):
                connection.close("the server stopped")
            self.pool.close()
            lifecycle.stop_all(self.features)
            self.coroutines.close()
            self.lifecycle.advance(lifecycle.STOPPED)
        self.emit("state", {"state": lifecycle.STOPPED})

    def restart(self, *, grace: float | None = None) -> None:
        """Restart the inner parts while clients stay connected.

        Requests that arrive during the restart are held back and answered
        afterwards. If a feature cannot start again, the server stops.
        """
        self.coroutines.require_another_thread("restart")
        with self._control:
            if self.state != lifecycle.RUNNING:
                raise LifecycleError(f"cannot restart a server that is {self.state}")
            self.lifecycle.advance(lifecycle.DRAINING)
            with self._cond:
                self._gate = _HOLD
            self._drain(self.limits.drain_seconds if grace is None else grace)
            self.pool.close()
            lifecycle.stop_all(self.features)
            self.lifecycle.advance(lifecycle.STARTING)
            try:
                self.pool.open()
                lifecycle.start_all(self.features, lambda f: f.start())
            except BaseException as exc:
                self._shut_gate("The server failed to restart")
                lifecycle.stop_all(self.open_transports)
                for connection in list(self.connections):
                    connection.close("the server failed to restart")
                self.pool.close()
                self.coroutines.close()
                self.lifecycle.advance(lifecycle.FAILED, exc)
                raise
            self.lifecycle.advance(lifecycle.RUNNING)
            self._open_gate()
        self.emit("state", {"state": lifecycle.RUNNING})

    def request_stop(self, reason: str) -> None:
        """Stop soon, from any thread, without waiting for it.

        Transports call this when their client is gone, and handlers can use it
        without deadlocking on their own request.
        """
        if self._stop_reason is None:
            self._stop_reason = reason
            threading.Thread(
                target=self._stop_when_started, args=(reason,), name="hallway-stop", daemon=True
            ).start()

    def _stop_when_started(self, reason: str) -> None:
        with self._control:  # a start in progress finishes first
            self.stop(reason)

    def wait(self, timeout: float | None = None) -> bool:
        """Block until the server has stopped. False if ``timeout`` passed."""
        return self.lifecycle.wait_for(lifecycle.STOPPED, lifecycle.FAILED, timeout=timeout)

    def run(
        self,
        *,
        reload_on_hangup: bool = False,
        on_signal: Callable[[str], bool] | None = None,
    ) -> int:
        """Start, block until stopped, and return a process exit code.

        SIGTERM and SIGINT stop the server; a second one ends the process at
        once. SIGHUP restarts it if ``reload_on_hangup`` is set, which suits a
        background service, and otherwise stops it, because the terminal that
        owned the process is gone. ``on_signal`` is called with the name of a
        signal first, and nothing else happens if it returns True.
        """
        from .signals import run_until_stopped

        return run_until_stopped(self, reload_on_hangup, on_signal)

    @staticmethod
    def _quietly(action: Callable[[], object]) -> None:
        try:
            action()
        except Exception:
            _log.exception("an error while stopping")

    def _drain(self, seconds: float) -> None:
        """Wait for running requests, then cancel those that are left."""

        def idle() -> bool:
            return all(ctx.long_lived for ctx in self._running)

        with self._cond:
            if self._cond.wait_for(idle, seconds):
                return
            left = [ctx for ctx in self._running if not ctx.long_lived]
        _log.warning("cancelling %d request(s) that did not finish in time", len(left))
        for ctx in left:
            ctx.cancel.cancel("the server is shutting down")
        with self._cond:
            finished = self._cond.wait_for(idle, 1.0)
            left = [ctx for ctx in self._running if not ctx.long_lived]
        if not finished:
            for ctx in left:
                text = "The server is shutting down before this was done"
                ctx.fail(RpcError(jsonrpc.INTERNAL_ERROR, text))

    # -- the gate --------------------------------------------------------

    def _open_gate(self) -> None:
        with self._cond:
            self._gate = _OPEN
            held, self._held = self._held, []
        for ctx in held:
            self._launch(ctx)

    def _shut_gate(self, message: str) -> None:
        with self._cond:
            self._gate = _SHUT
            held, self._held = self._held, []
        for ctx in held:
            ctx.fail(RpcError(jsonrpc.INTERNAL_ERROR, message))

    # -- requests --------------------------------------------------------

    def dispatch(self, ctx: RequestContext) -> None:
        """Run a request, or hold it back while the server is restarting."""
        refusal: RpcError | None = None
        with self._cond:
            if self._gate == _HOLD and self.methods[ctx.method].lane != INLINE:
                # Inline methods need nothing that has to be started. Above
                # all, "initialize" decides how the messages after it are read.
                if len(self._held) < self.limits.max_queue:
                    self._held.append(ctx)
                    return
                refusal = busy()
            elif self._gate == _SHUT:
                refusal = RpcError(jsonrpc.INTERNAL_ERROR, jsonrpc.NOT_BEGUN)
        if refusal is not None:
            ctx.fail(refusal, early=True)
            return
        self._launch(ctx)

    def _launch(self, ctx: RequestContext) -> None:
        spec = self.methods[ctx.method]
        with self._cond:
            self._running.add(ctx)
        if spec.lane == INLINE:
            self._execute(ctx, spec)
        elif not self.pool.submit(lambda: self._execute(ctx, spec), lane=spec.lane):
            ctx.fail(busy(), early=True)

    def _execute(self, ctx: RequestContext, spec: MethodSpec) -> None:
        if ctx.finished:  # cancelled while it was waiting for a thread
            self._forget_running(ctx)
            return
        if self.governor is not None and spec.lane != INLINE:
            self.governor.look()
        try:
            value = spec.handler(ctx, ctx.params)
        except InputRequired as need:
            from . import interact

            try:
                ctx.respond(interact.input_required(ctx, need))
            except RpcError as exc:
                ctx.fail(exc)
        except RpcError as exc:
            ctx.fail(exc)
        except CannotAsk as exc:
            from . import interact

            ctx.fail(interact.missing_capability(ctx, str(exc), exc.capability))
        except RequestCancelled:
            # If the client cancelled, the request is finished already and
            # this has no effect. Otherwise the server itself cancelled it.
            reason = ctx.cancel.reason or "cancelled"
            ctx.fail(RpcError(jsonrpc.INTERNAL_ERROR, f"The request was cancelled: {reason}"))
        except (Exception, SystemExit):
            _log.exception("%s failed", ctx.method)
            ctx.fail(RpcError(jsonrpc.INTERNAL_ERROR, "Internal error"))
        else:
            if value is PENDING:
                return
            ctx.respond(value)
        self._forget_running(ctx)

    def request_finished(self, ctx: RequestContext, outcome: str, code: int | None) -> None:
        """Called once per request, after its final message was queued."""
        # A cancelled handler may still be running. It stays in the set, so
        # that a shutdown waits for it, until _execute removes it.
        if outcome != "cancelled" or ctx.long_lived:
            self._forget_running(ctx)
        if self._observers or log.enabled("debug"):
            took = round((time.monotonic() - ctx.started) * 1000, 1)
            _log.debug("%s %s in %.1f ms", ctx.method, outcome, took)
            data = {"method": ctx.method, "outcome": outcome, "ms": took, "code": code}
            self.emit("request", data)

    def _forget_running(self, ctx: RequestContext) -> None:
        with self._cond:
            self._running.discard(ctx)
            self._cond.notify_all()

    def connection_opened(self, connection: Connection) -> None:
        with self._cond:
            self.connections.add(connection)

    def connection_closed(self, connection: Connection) -> None:
        with self._cond:
            self.connections.discard(connection)

    # -- methods every server has ----------------------------------------

    def _install_core_methods(self) -> None:
        modern = (versions.MODERN,)
        legacy = (versions.LEGACY,)
        self.method("server/discover", self._discover, lane=INLINE, eras=modern)
        self.method("subscriptions/listen", self.hub.listen, lane=INLINE, eras=modern)
        self.method("initialize", self._initialize, lane=INLINE, eras=legacy)
        self.method("ping", lambda ctx, params: {}, lane=INLINE, eras=legacy)
        self.method("logging/setLevel", self._set_log_level, lane=INLINE, eras=legacy)

    def _discover(self, ctx: RequestContext, params: dict[str, Any]) -> dict[str, Any]:
        value: dict[str, Any] = {
            "supportedVersions": list(
                versions.SUPPORTED_VERSIONS
                if ctx.connection.allow_legacy
                else versions.MODERN_VERSIONS
            ),
            "capabilities": self.capabilities(versions.MODERN),
            "ttlMs": 60_000,
            "cacheScope": "private",
            **self._own_meta(),
        }
        instructions = self.current_instructions()
        if instructions:
            value["instructions"] = instructions
        return value

    def _initialize(self, ctx: RequestContext, params: dict[str, Any]) -> dict[str, Any]:
        requested = params.get("protocolVersion")
        if not isinstance(requested, str):
            raise RpcError(
                jsonrpc.INVALID_PARAMS, 'Invalid params: "protocolVersion" must be a string'
            )
        capabilities = params.get("capabilities")
        client_info = params.get("clientInfo")
        version = versions.negotiate_legacy(requested)
        connection = ctx.connection
        self.hub.remove_legacy(connection)
        connection.legacy = LegacySession(
            version,
            capabilities if isinstance(capabilities, dict) else {},
            client_info if isinstance(client_info, dict) else {},
        )
        name = connection.legacy.client_info.get("name", "an unnamed client")
        _log.debug("%s connected with protocol %s", name, version)
        value: dict[str, Any] = {
            "protocolVersion": version,
            "capabilities": self.capabilities(versions.LEGACY),
            "serverInfo": self.info(version),
            **self._own_meta(),
        }
        instructions = self.current_instructions()
        if instructions:
            value["instructions"] = instructions
        return value

    def _set_log_level(self, ctx: RequestContext, params: dict[str, Any]) -> dict[str, Any]:
        level = params.get("level")
        if not isinstance(level, str) or level not in versions.LOG_LEVELS:
            raise RpcError(
                jsonrpc.INVALID_PARAMS,
                f"Invalid params: level must be one of {', '.join(versions.LOG_LEVELS)}",
            )
        if ctx.connection.legacy is not None:
            ctx.connection.legacy.log_level = level
        return {}
