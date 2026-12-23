"""Telling clients that something changed.

Modern clients open a ``subscriptions/listen`` request and name what they want
to hear about. Legacy clients get list changes automatically once they are
initialized, and resource updates after ``resources/subscribe``.
"""

from __future__ import annotations

import threading

from .. import log
from ..errors import RpcError
from ..protocol import jsonrpc, versions
from ..protocol.uri import normalize

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable, Iterable
    from typing import Any

    from .connection import Connection
    from .context import RequestContext

_log = log.get("subscriptions")

TOOLS = "tools"
PROMPTS = "prompts"
RESOURCES = "resources"
RESOURCE_UPDATES = "resource_updates"

_FILTER_FIELDS = {
    "toolsListChanged": TOOLS,
    "promptsListChanged": PROMPTS,
    "resourcesListChanged": RESOURCES,
}

#: Returned by a handler whose request stays open.
PENDING: dict[str, Any] = {"pending": True}


class _Listener:
    __slots__ = ("ctx", "kinds", "uris")

    def __init__(self, ctx: RequestContext, kinds: set[str], uris: tuple[str, ...]) -> None:
        self.ctx = ctx
        self.kinds = kinds
        self.uris = uris


def covered_as(subscribed: Iterable[str], changed: str) -> str | None:
    """What to call a changed resource, if one of the subscriptions covers it.

    A subscription to a directory also covers what is inside it. A client may
    write an address differently, and then expects to see its own spelling.
    """
    changed = normalize(changed)
    inside = None
    for uri in subscribed:
        usual = normalize(uri)
        if usual == changed:
            return uri
        if changed.startswith(usual.rstrip("/") + "/"):
            inside = changed
    return inside


class Hub:
    """Knows who listens to what, and delivers change notifications."""

    def __init__(self, max_uris: int = 256) -> None:
        self._lock = threading.RLock()
        self._listeners: dict[int, _Listener] = {}
        self._legacy: set[Connection] = set()
        self._offered: set[str] = set()
        self._watchers: list[Callable[[], object]] = []
        self._max_uris = max_uris
        #: Tells whether there is a resource with this address.
        self.knows: Callable[[str], bool] = lambda uri: True

    # -- what the server can report --------------------------------------

    def offer(self, *kinds: str) -> None:
        """Declare change events that this server is able to send."""
        self._offered.update(kinds)

    def on_interest(self, callback: Callable[[], object]) -> None:
        """Call back whenever someone starts or stops listening.

        Components that have to poll for changes use this to poll only while
        there is somebody to tell, which matters for the battery.
        """
        self._watchers.append(callback)

    def wanted(self, kind: str) -> bool:
        """Whether any client would receive an event of this kind."""
        with self._lock:
            if self.asked_for(kind):
                return True
            if kind == RESOURCE_UPDATES:
                return bool(self.watched_uris())
            return bool(self._legacy)

    def asked_for(self, kind: str) -> bool:
        """Whether a client has named this kind of event.

        Legacy clients cannot. They hear about every changed list.
        """
        with self._lock:
            return any(kind in entry.kinds for entry in self._listeners.values())

    def watched_uris(self) -> set[str]:
        with self._lock:
            uris = {uri for entry in self._listeners.values() for uri in entry.uris}
            for connection in self._legacy:
                if connection.legacy is not None:
                    uris |= connection.legacy.subscriptions
            return uris

    # -- clients ---------------------------------------------------------

    def listen(self, ctx: RequestContext, params: dict[str, Any]) -> dict[str, Any]:
        """Handler for ``subscriptions/listen``."""
        requested = params.get("notifications")
        if not isinstance(requested, dict):
            raise RpcError(
                jsonrpc.INVALID_PARAMS, 'Invalid params: "notifications" must be an object'
            )
        honored: dict[str, Any] = {}
        kinds = set()
        for field, kind in _FILTER_FIELDS.items():
            value = requested.get(field)
            if value is not None and not isinstance(value, bool):
                raise RpcError(jsonrpc.INVALID_PARAMS, f'Invalid params: "{field}" must be boolean')
            if value and kind in self._offered:
                honored[field] = True
                kinds.add(kind)
        uris = requested.get("resourceSubscriptions")
        if uris is None:
            uris = []
        if not isinstance(uris, list) or not all(isinstance(uri, str) for uri in uris):
            raise RpcError(
                jsonrpc.INVALID_PARAMS,
                'Invalid params: "resourceSubscriptions" must be a list of URIs',
            )
        if RESOURCE_UPDATES in self._offered and uris:
            uris = [uri for uri in dict.fromkeys(uris[: self._max_uris]) if self.knows(uri)]
            honored["resourceSubscriptions"] = uris
        else:
            uris = []
        ctx.long_lived = True
        entry = _Listener(ctx, kinds, tuple(uris))
        with self._lock:
            # The acknowledgement must come before any other notification, so
            # it is queued under the same lock that publishing takes.
            ctx.notify(
                "notifications/subscriptions/acknowledged",
                {"_meta": {versions.META_SUBSCRIPTION_ID: ctx.id}, "notifications": honored},
            )
            self._listeners[id(ctx)] = entry
        ctx.cancel.on_cancel(lambda: self._remove(ctx))
        self._interest_changed()
        return PENDING

    def _remove(self, ctx: RequestContext) -> None:
        with self._lock:
            removed = self._listeners.pop(id(ctx), None)
        if removed is not None:
            self._interest_changed()

    def add_legacy(self, connection: Connection) -> None:
        """A legacy client finished its handshake."""
        with self._lock:
            self._legacy.add(connection)
        self._interest_changed()

    def remove_legacy(self, connection: Connection) -> None:
        with self._lock:
            known = connection in self._legacy
            self._legacy.discard(connection)
        if known:
            self._interest_changed()

    def subscribe_legacy(self, ctx: RequestContext, uri: str, wanted: bool) -> None:
        """Handler logic for ``resources/subscribe`` and ``unsubscribe``."""
        session = ctx.connection.legacy
        if session is None:
            return
        with self._lock:
            if wanted:
                if len(session.subscriptions) >= self._max_uris:
                    raise RpcError(jsonrpc.INVALID_PARAMS, "Too many resource subscriptions")
                session.subscriptions.add(uri)
            else:
                session.subscriptions.discard(uri)
        self._interest_changed()

    def close_all(self) -> None:
        """End every subscription properly, because the server is stopping."""
        with self._lock:
            entries = list(self._listeners.values())
            self._listeners.clear()
        for entry in entries:
            ctx = entry.ctx
            if ctx.respond({"_meta": {versions.META_SUBSCRIPTION_ID: ctx.id}}) and ctx.sink.shared:
                # A shared stream stays open, so the specification also wants
                # the end of this subscription announced there.
                ctx.sink.send(
                    jsonrpc.encode(
                        jsonrpc.notification(
                            "notifications/cancelled",
                            {"requestId": ctx.id, "reason": "The server is shutting down"},
                        )
                    ),
                    jsonrpc.NOTIFICATION,
                )

    # -- events ----------------------------------------------------------

    def list_changed(self, kind: str) -> int:
        """Announce that the list of tools, prompts or resources changed."""
        method = f"notifications/{kind}/list_changed"
        sent = 0
        with self._lock:
            for entry in self._listeners.values():
                if kind in entry.kinds:
                    params = {"_meta": {versions.META_SUBSCRIPTION_ID: entry.ctx.id}}
                    sent += entry.ctx.notify(method, params, key=(method, id(entry.ctx)))
            if kind in self._offered and self._legacy:
                payload = jsonrpc.encode(jsonrpc.notification(method))
                for connection in self._legacy:
                    sent += connection.standalone.send(payload, jsonrpc.NOTIFICATION, key=method)
        return sent

    def resource_updated(self, uri: str) -> int:
        """Announce that the content of one resource changed."""
        method = "notifications/resources/updated"
        sent = 0
        with self._lock:
            for entry in self._listeners.values():
                name = covered_as(entry.uris, uri)
                if name is not None:
                    params = {"_meta": {versions.META_SUBSCRIPTION_ID: entry.ctx.id}, "uri": name}
                    sent += entry.ctx.notify(method, params, key=(method, name, id(entry.ctx)))
            for connection in self._legacy:
                session = connection.legacy
                name = None if session is None else covered_as(session.subscriptions, uri)
                if name is not None:
                    payload = jsonrpc.encode(jsonrpc.notification(method, {"uri": name}))
                    sent += connection.standalone.send(
                        payload, jsonrpc.NOTIFICATION, key=(method, name)
                    )
        return sent

    def _interest_changed(self) -> None:
        for callback in list(self._watchers):
            try:
                callback()
            except Exception:
                _log.exception("an interest callback failed")
