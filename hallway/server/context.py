"""The object a handler uses to learn about, and talk to, its client."""

from __future__ import annotations

import threading
import time

from .. import log
from ..errors import RpcError
from ..protocol import jsonrpc, versions
from ..throttle import Throttle
from .cancel import CancelToken
from .clock import Clock

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Hashable
    from typing import Any

    from ..transport.base import Sink
    from .connection import Connection
    from .core import Server

_log = log.get("request")


class RequestContext:
    """One request while it is being handled.

    Exactly one final message is sent per request, whichever of
    :meth:`respond`, :meth:`fail` and :meth:`abandon` comes first. Progress and
    log messages after that point are dropped, as the protocol demands.
    """

    __slots__ = (
        "_finished",
        "_lock",
        "_progress_throttle",
        "_progress_value",
        "answers",
        "cancel",
        "client_capabilities",
        "client_info",
        "clock",
        "connection",
        "era",
        "id",
        "log_level",
        "long_lived",
        "max_text",
        "meta",
        "method",
        "params",
        "progress_token",
        "protocol_version",
        "server",
        "sink",
        "started",
        "uses",
    )

    def __init__(
        self,
        server: Server,
        connection: Connection,
        sink: Sink,
        request_id: str | int,
        method: str,
        params: dict[str, Any],
        era: str,
        meta: versions.RequestMeta,
    ) -> None:
        self.server = server
        self.connection = connection
        self.sink = sink
        self.id = request_id
        self.method = method
        self.params = params
        self.era = era
        self.protocol_version = meta.protocol_version
        self.client_capabilities = meta.client_capabilities
        self.client_info = meta.client_info
        self.log_level = meta.log_level
        self.progress_token = meta.progress_token
        self.meta = meta.raw
        self.cancel = CancelToken()
        self.clock = Clock()
        self.started = time.monotonic()
        #: What the server's own language model has answered. If the client has
        #: to repeat the request, this is not asked again.
        self.answers: dict[str, dict[str, Any]] = {}
        #: How much of what the server offers was used for it. See :mod:`.inner`.
        self.uses = [0]
        #: How many characters the result should have at most.
        self.max_text = 20_000
        #: Set for ``subscriptions/listen``, which does not end by itself.
        self.long_lived = False
        self._lock = threading.Lock()
        self._finished = False
        self._progress_value: float | None = None
        self._progress_throttle: Throttle | None = None

    # -- facts about the client ------------------------------------------

    @property
    def principal(self) -> str:
        """Who is asking, as established by the transport."""
        return self.connection.principal

    @property
    def modern(self) -> bool:
        return self.era == versions.MODERN

    def client_at_least(self, version: str) -> bool:
        return versions.at_least(self.protocol_version, version)

    def client_supports(self, capability: str, mode: str | None = None) -> bool:
        """Whether the client declared a capability, e.g. ``("elicitation", "url")``."""
        declared = self.client_capabilities.get(capability)
        if not isinstance(declared, dict):
            return False
        if mode is None:
            return True
        if capability == "elicitation" and mode == "form":
            # An empty object has always meant "forms".
            return "form" in declared or "url" not in declared
        return mode in declared

    # -- messages while the request runs ---------------------------------

    def notify(
        self,
        method: str,
        params: dict[str, Any],
        *,
        key: Hashable | None = None,
        droppable: bool = False,
    ) -> bool:
        """Send a notification that belongs to this request."""
        payload = jsonrpc.encode(jsonrpc.notification(method, params))
        with self._lock:
            if self._finished:
                return False
            return self.sink.send(payload, jsonrpc.NOTIFICATION, key=key, droppable=droppable)

    def progress(
        self, progress: float, total: float | None = None, message: str | None = None
    ) -> bool:
        """Report progress, if the client asked for it.

        Values that do not increase are ignored, and updates are rate limited,
        so handlers may call this as often as they like.
        """
        if self.progress_token is None:
            return False
        with self._lock:
            previous = self._progress_value
            if self._finished or (previous is not None and not progress > previous):
                return False
            if self._progress_throttle is None:
                self._progress_throttle = Throttle(self.server.limits.progress_interval)
            done = total is not None and progress >= total
            if not self._progress_throttle.allows() and not done:
                return False
            params: dict[str, Any] = {"progressToken": self.progress_token, "progress": progress}
            if total is not None:
                params["total"] = total
            if message is not None and self.client_at_least("2025-03-26"):
                params["message"] = message
            payload = jsonrpc.encode(jsonrpc.notification("notifications/progress", params))
            self._progress_value = progress
            return self.sink.send(payload, jsonrpc.NOTIFICATION, droppable=True)

    def pulse(self, message: str) -> bool:
        """Show that the work goes on, while nobody knows how much is left.

        The value gets a little closer to the next whole number each time, but
        never reaches it, because that would be the next step.
        """
        value = self._progress_value or 0.0
        return self.progress(value + (int(value) + 1 - value) * 0.01, None, message)

    def log(self, level: str, data: Any, logger: str | None = None) -> bool:
        """Send a log message, if the client asked for messages of this level."""
        if level not in versions.LOG_LEVELS:
            raise ValueError(f"unknown log level {level!r}")
        wanted = self.log_level
        if self.connection.legacy is not None and self.era == versions.LEGACY:
            wanted = self.connection.legacy.log_level
        if wanted is None or versions.LOG_LEVELS[level] < versions.LOG_LEVELS[wanted]:
            return False
        params: dict[str, Any] = {"level": level, "data": data}
        if logger is not None:
            params["logger"] = logger
        return self.notify("notifications/message", params, droppable=True)

    def ask_client(self, requests: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
        """Get answers from the user or the client's model.

        ``requests`` maps keys to request objects. A modern client is answered
        with ``input_required`` and repeats its request, which means the
        *handler runs again from the start*; the answers given so far are then
        returned without asking again. A legacy client is asked directly.
        """
        from . import interact

        return interact.ask(self, requests)

    # -- the end of the request ------------------------------------------

    @property
    def finished(self) -> bool:
        return self._finished

    def respond(self, value: dict[str, Any]) -> bool:
        """Send the result. Returns False if the request was already finished."""
        try:
            payload = jsonrpc.encode(jsonrpc.result(self.id, self._dress(value)))
        except (TypeError, ValueError, RecursionError) as exc:
            _log.error("%s returned something JSON cannot express: %s", self.method, exc)
            return self.fail(RpcError(jsonrpc.INTERNAL_ERROR, "Internal error: invalid result"))
        return self._finish("ok", payload, None, False)

    def fail(self, exc: RpcError, *, early: bool = False) -> bool:
        try:
            payload = jsonrpc.encode(jsonrpc.error(self.id, exc))
        except (TypeError, ValueError, RecursionError):
            plain = RpcError(exc.code, str(exc.message))
            payload = jsonrpc.encode(jsonrpc.error(self.id, plain))
        return self._finish("error", payload, exc.code, early)

    def abandon(self) -> bool:
        """Finish without a response, because the client cancelled."""
        return self._finish("cancelled", None, None, False)

    def _finish(
        self, outcome: str, payload: bytes | None, error_code: int | None, early: bool
    ) -> bool:
        with self._lock:
            if self._finished:
                return False
            self._finished = True
            # First make the id available again: the client may reuse it as
            # soon as it has read the response.
            self.connection.forget(self)
            if payload is None:
                self.sink.abandon()
            else:
                self.sink.send(payload, jsonrpc.RESPONSE, error_code=error_code, early=early)
        self.server.request_finished(self, outcome, error_code)
        return True

    def _dress(self, value: dict[str, Any]) -> dict[str, Any]:
        """Add or remove the fields that differ between protocol eras."""
        dressed = dict(value)
        if self.era == versions.MODERN:
            dressed.setdefault("resultType", "complete")
            meta = dict(dressed.get("_meta") or {})
            meta.setdefault(versions.META_SERVER_INFO, self.server.info(self.protocol_version))
            dressed["_meta"] = meta
        else:
            for field in ("resultType", "ttlMs", "cacheScope"):
                dressed.pop(field, None)
        return dressed
