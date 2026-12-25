"""``resources/list``, ``resources/templates/list``, ``resources/read`` and subscriptions."""

from __future__ import annotations

import json
import time

from .. import log
from ..device.paths import is_from_app, is_place
from ..errors import CannotAsk, NotFound, RpcError, ToolError
from ..kit.inline import Shelf
from ..protocol import jsonrpc, versions
from ..protocol.uri import MAX_LENGTH, has_scheme, normalize
from ..registry import definitions, listing
from ..registry.definitions import RESOURCE, TEMPLATE, DefinitionError
from ..registry.registry import bad_cursor, make_cursor, open_cursor
from ..server import inner
from .checks import check_values
from .updates import Updates

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable
    from typing import Any

    from ..protocol.uri_template import Template
    from ..registry.registry import Entry, Registry
    from ..server.context import RequestContext
    from ..server.core import Server

_log = log.get("resources")

#: How long clients may rely on a list if parts of it can change unnoticed.
_INDEX_FRESH_MS = 5_000
#: How many resources :meth:`Resources.without_tool` collects.
_MAX_FOUND = 1_000


class Resources:
    """The part of a server that offers data under addresses.

    An address belongs to the resource that has exactly this one, or else to
    the template that fits best. ``timeout`` applies to the application's own
    resources that do not set one.
    """

    name = "resources"

    def __init__(
        self, registry: Registry, *, timeout: float | None = 30.0, data_dir: str = ""
    ) -> None:
        self.registry = registry
        self._shelf = Shelf(registry, "resources", seconds=timeout)
        self._shelf.data_dir = data_dir
        self._server: Server | None = None
        self._templates: dict[str, Template] = {}
        self._updates = Updates(self)
        #: Knows the addresses of shared files. See :meth:`address`.
        self.short_names: Callable[[str], str] | None = None
        #: Finds the full path of a file that is shared, by the name that a model uses.
        self.locate: Callable[[str], str] | None = None
        #: Asked for addresses that are not in any list, such as those that the tools
        #: of another server mention. Returns None for what it does not know either.
        self.unlisted: Callable[[str], Entry | None] | None = None

    def add(self, *things: Any) -> None:
        """Offer functions marked with ``@resource``, :class:`Resource` objects or classes.

        May also be called while the server is running.
        """
        self._shelf.add(*things)

    def remove(self, *uris: str) -> bool:
        """Withdraw resources and templates that were added with :meth:`add`.

        Returns False if there were none.
        """
        return self._shelf.remove((kind, uri) for uri in uris for kind in (RESOURCE, TEMPLATE)) > 0

    def updated(self, uri: str) -> None:
        """Tell the clients that have subscribed to a resource to read it again."""
        if self._server is not None:
            self._server.hub.resource_updated(uri)

    # -- as a part of a server --------------------------------------------

    def install(self, server: Server) -> None:
        self._server = server
        server.method("resources/list", self._list)
        listing.install(server, self.registry, TEMPLATE)
        server.method("resources/read", self._read, lane="heavy")
        for method in (self._subscribe, self._unsubscribe):
            name = f"resources/{method.__name__[1:]}"
            server.method(name, method, eras=(versions.LEGACY,))
        server.offers[inner.RESOURCE] = lambda request, uri, _: self.read(uri, request)
        server.hub.offer("resource_updates")
        server.hub.knows = self._knows
        server.hub.on_interest(self._updates.interest_changed)
        self.registry.on_change(self._updates.registry_changed)

    def capabilities(self, era: str) -> dict[str, Any]:
        return {"resources": {"listChanged": True, "subscribe": True}}

    def start(self) -> None:
        self._shelf.publish()
        self._updates.start(self._server)

    def stop(self) -> None:
        self._updates.stop()

    # -- finding ---------------------------------------------------------

    def find(self, uri: str) -> tuple[Entry, dict[str, Any]]:
        """What an address belongs to, and the values of the variables in it.

        Raises :class:`NotFound`.
        """
        if len(uri) > MAX_LENGTH:
            raise NotFound(f"There is no resource with an address of {len(uri)} characters")
        usual = normalize(uri)
        entry = self.registry.get(RESOURCE, uri) or self.registry.get(RESOURCE, usual)
        if entry is not None:
            return entry, {}
        best: tuple[tuple[int, int], Entry, dict[str, Any]] | None = None
        for entry in self.registry.entries(TEMPLATE):
            template = self.template(entry.key)
            if best is None or template.weight > best[0]:
                values = template.match_normalized(usual)
                if values is not None:
                    best = template.weight, entry, values
        if best is None:
            other = self.unlisted(uri) if self.unlisted is not None else None
            if other is not None:
                return other, {}
            raise NotFound(f"There is no {uri}{self._similar(uri)}")
        return best[1], best[2]

    def template(self, text: str) -> Template:
        """The template with this text, which is prepared only once."""
        known = self._templates.get(text)
        if known is None:
            from ..protocol.uri_template import Template

            if len(self._templates) > 1000:
                self._templates.clear()
            known = self._templates[text] = Template(text)
        return known

    def address(self, name: str) -> str:
        """The address behind a short name, such as ``notes/todo.md``.

        Shared files have one: the name of the folder, and the path inside. They
        can also be in a place such as ``documents:``. What is an address of this
        server already stays as it is.
        """
        text = name.strip()
        if self.short_names is None:
            return name
        if has_scheme(text):
            means_file = is_place(text) or is_from_app(text)
            if not means_file or self._knows(text):
                return name
        return self.short_names(name)

    def _similar(self, uri: str) -> str:
        from difflib import get_close_matches

        known = [
            entry.key for kind in (RESOURCE, TEMPLATE) for entry in self.registry.entries(kind)
        ]
        found = get_close_matches(uri, known, n=1)
        if found:
            return f". Did you mean {found[0]}?"
        if self.short_names is None and not has_scheme(uri) and ("/" in uri or "." in uri):
            return (
                ", because no folder is shared. Start the server with one, such as --read ~/notes"
            )
        return ""

    def _knows(self, uri: str) -> bool:
        try:
            self.find(uri)
        except NotFound:
            return False
        return True

    # -- reading ---------------------------------------------------------

    def read(self, uri: str, request: RequestContext) -> dict[str, Any]:
        """Read a resource on behalf of a client. Returns a ``ReadResourceResult``.

        Shared files can also be called by their short name, see :meth:`address`.
        Raises :class:`NotFound` or another :class:`ToolError`, and
        :class:`RpcError` if the address is wrong.
        """
        self.registry.refresh()
        uri = self.address(uri)
        entry, values = self.find(uri)
        values = check_values(entry, uri, values)
        started = time.monotonic()
        failed = True
        try:
            found = entry.target.serve({"uri": uri, "arguments": values}, request)
            failed = False
        finally:
            milliseconds = round((time.monotonic() - started) * 1000, 1)
            _log.debug("%s %s in %.1f ms", uri, "failed" if failed else "read", milliseconds)
            if self._server is not None:
                data = {"uri": uri, "failed": failed, "ms": milliseconds}
                self._server.emit("resource", data)
        # What the user has answered to a question is nothing to keep.
        asked = request.params.get("requestState") is not None
        fresh = 0 if asked else found.get("ttlMs", entry.extra.get("fresh", 0))
        return {**found, "ttlMs": fresh, "cacheScope": "private"}

    def _read(self, request: RequestContext, params: dict[str, Any]) -> dict[str, Any]:
        uri = _uri(params)
        try:
            return self.read(uri, request)
        except CannotAsk:
            raise  # the protocol has an error of its own for this
        except NotFound as exc:
            raise _not_found(request, uri, exc) from None
        except ToolError as exc:
            raise RpcError(jsonrpc.INTERNAL_ERROR, str(exc), {"uri": uri}) from None

    # -- the list --------------------------------------------------------

    def without_tool(self, request: RequestContext) -> list[dict[str, Any]]:
        """Everything with an address of its own that no other tool can reach.

        Not without limit, though.
        """
        self.registry.refresh()
        found = [
            entry.definition
            for entry in self.registry.entries(RESOURCE)
            if not entry.extra.get("has_tool")
        ]
        for entry in self.registry.entries(TEMPLATE):
            if entry.extra.get("index") and not entry.extra.get("has_tool"):
                after = None
                while len(found) < _MAX_FOUND:
                    params = {"after": after, "size": listing.PAGE_SIZE}
                    page, after = self._indexed(entry, params, request)
                    found += page
                    if after is None or not page:
                        break
        return found[:_MAX_FOUND]

    def _list(self, request: RequestContext, params: dict[str, Any]) -> dict[str, Any]:
        """All resources with an address of their own, then those of the templates."""
        self.registry.refresh()
        cursor = params.get("cursor")
        label, position = (RESOURCE, "") if cursor is None else open_cursor(cursor)
        found: list[dict[str, Any]] = []
        following = None
        start: tuple[str, Any] = "", None
        if label == "index":
            start = _index_position(position)
        else:
            entries, following = self.registry.page(RESOURCE, cursor, listing.PAGE_SIZE)
            found = [entry.definition for entry in entries]
        indexes = [entry for entry in self.registry.entries(TEMPLATE) if entry.extra.get("index")]
        if following is None and indexes:
            following = self._add_indexed(request, found, indexes, *start)
            self._updates.list_was_read()
        value: dict[str, Any] = {
            "resources": [
                definitions.render(RESOURCE, definition, request.protocol_version)
                for definition in found
            ],
            "ttlMs": _INDEX_FRESH_MS if indexes else listing.FRESH_MS,
            "cacheScope": "private",
        }
        if following is not None:
            value["nextCursor"] = following
        return value

    def _add_indexed(
        self,
        request: RequestContext,
        found: list[dict[str, Any]],
        indexes: list[Entry],
        first: str,
        after: Any,
    ) -> str | None:
        """Fill up a page with what the templates stand for. Returns a cursor."""
        for entry in indexes:
            if entry.key < first:
                continue
            if entry.key > first:
                after = None
            while len(found) < listing.PAGE_SIZE:
                params = {"after": after, "size": listing.PAGE_SIZE - len(found)}
                page, after = self._indexed(entry, params, request)
                found += page
                if after is None or not page:
                    after = None
                    break
            else:
                return make_cursor("index", json.dumps([entry.key, after]))
        return None

    def _indexed(
        self, entry: Entry, params: dict[str, Any], request: RequestContext
    ) -> tuple[list[dict[str, Any]], Any]:
        """A part of what one template stands for."""
        try:
            answer = entry.target.serve(params, request, "enumerate")
        except (ToolError, RpcError) as exc:
            # The others should not suffer from it.
            _log.warning("cannot list %s: %s", entry.key, exc)
            return [], None
        good = []
        for definition in answer["resources"]:
            try:
                definitions.check_shape(RESOURCE, definition)
            except DefinitionError as exc:
                _log.warning("%s lists something wrong: %s", entry.key, exc)
            else:
                good.append(definition)
        return good, answer.get("next")

    # -- subscriptions of legacy clients ---------------------------------

    def _subscribe(self, request: RequestContext, params: dict[str, Any]) -> dict[str, Any]:
        uri = _uri(params)
        self.registry.refresh()
        try:
            self.find(uri)
        except NotFound as exc:
            raise _not_found(request, uri, exc) from None
        request.server.hub.subscribe_legacy(request, uri, True)
        return {}

    def _unsubscribe(self, request: RequestContext, params: dict[str, Any]) -> dict[str, Any]:
        request.server.hub.subscribe_legacy(request, _uri(params), False)
        return {}


def _index_position(text: str) -> tuple[str, Any]:
    """Which template a cursor continues with, and where in its index."""
    try:
        key, after = json.loads(text)
    except (ValueError, TypeError, RecursionError):
        raise bad_cursor() from None
    if not isinstance(key, str) or isinstance(after, dict):
        raise bad_cursor()
    return key, after


def _uri(params: dict[str, Any]) -> str:
    uri = params.get("uri")
    if not isinstance(uri, str) or not uri:
        raise RpcError(jsonrpc.INVALID_PARAMS, 'Invalid params: "uri" must be a string')
    return uri


def _not_found(request: RequestContext, uri: str, exc: NotFound) -> RpcError:
    code = jsonrpc.INVALID_PARAMS if request.modern else jsonrpc.LEGACY_RESOURCE_NOT_FOUND
    return RpcError(code, str(exc), {"uri": uri})
