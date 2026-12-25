"""The client itself: negotiation, requests, subscriptions."""

from __future__ import annotations

import collections
import itertools
import threading

from .. import __version__, log
from ..errors import HallwayError, RpcError, TransportError
from ..protocol import jsonrpc, versions
from .links import TRANSPORT_KEY, Link, MemoryLink, StdioLink, UnixLink, transport_failure

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
    from typing import Any

    from ..aio import AsyncClient
    from ..server.cancel import CancelToken
    from ..server.clock import Clock
    from ..server.core import Server

    Progress = Callable[[float, float | None, str | None], object]
    Answer = Callable[[dict[str, Any]], dict[str, Any]]
    #: Gets a result that asks for input. Returns what the next request needs.
    OnInput = Callable[[dict[str, Any]], dict[str, Any]]

_log = log.get("client")

#: A server that keeps asking for input is given up on after this many rounds.
MAX_ROUNDS = 10
#: How often to look at a clock that may stand still.
_LOOK_SECONDS = 0.05
_NOT_CONNECTED = "the client is not connected; call connect() or use it in a with statement"


class ClientError(HallwayError):
    """The server did not answer, or the answer made no sense.

    Everything that is wrong with the connection is reported this way. Errors
    that the server itself reports are :class:`~hallway.errors.RpcError`.
    """

    #: The HTTP status, if the server refused the request with nothing else, and 0 if
    #: the connection broke before there was an answer.
    status: int | None = None
    #: The server cannot have seen the request. So it is safe to send it again.
    unsent = False


class _Call:
    """A request that is waiting for its response."""

    __slots__ = ("done", "on_progress", "reply")

    def __init__(self, on_progress: Progress | None) -> None:
        self.done = threading.Event()
        self.reply: dict[str, Any] | None = None
        self.on_progress = on_progress

    def finish(self, reply: dict[str, Any]) -> None:
        if not self.done.is_set():
            self.reply = reply
            self.done.set()

    def wait(self, seconds: float, clock: Clock | None) -> bool:
        """Returns False if the time is up before there is an answer."""
        if clock is None:
            return self.done.wait(seconds)
        limit = clock.now() + seconds
        while not self.done.is_set():
            # The clock may stand still in the meantime, so this may need several rounds.
            left = limit - clock.now()
            if left <= 0:
                return False
            self.done.wait(max(left, _LOOK_SECONDS))
        return True


class Client:
    """Talks to one MCP server. Use it as a context manager.

    ::

        with Client.stdio(["hallway", "serve"]) as client:
            for tool in client.list_tools():
                print(tool["name"])
            print(client.call_tool("now")["content"])

    Both protocol eras are supported: the client asks for ``server/discover``
    first and falls back to the ``initialize`` handshake for older servers.

    In an application with an event loop, write ``async with Client.stdio(...) as
    client`` and await the methods: see :mod:`hallway.aio`.
    """

    def __init__(
        self,
        link: Link,
        *,
        name: str = "hallway-client",
        version: str = __version__,
        timeout: float = 60.0,
        protocol: str = "auto",
        on_elicit: Answer | None = None,
        on_url: Answer | None = None,
        on_sample: Answer | None = None,
        roots: Sequence[dict[str, Any]] | None = None,
        on_log: Callable[[dict[str, Any]], object] | None = None,
        on_change: Callable[[str, dict[str, Any]], object] | None = None,
        on_lost: Callable[[str], object] | None = None,
        log_level: str | None = None,
        discover_seconds: float = 20.0,
    ) -> None:
        """
        ``protocol`` is ``"auto"``, ``"modern"``, ``"legacy"`` or an exact
        version. ``on_elicit`` lets the user fill in a form, ``on_url`` lets
        them open a page, and ``on_sample`` lets a model answer. Without them,
        the server is told that this client cannot do that.
        ``on_change(method, params)`` receives change notifications from legacy
        servers; for modern ones use :meth:`listen`. ``on_lost(problem)`` is called
        if the connection breaks, or can no longer report changes. A server that has not
        answered ``server/discover`` after ``discover_seconds`` is taken for a legacy one.
        """
        self._link = link
        self._name = name
        self._version = version
        self._timeout = timeout
        self._protocol = protocol
        self._discover_seconds = discover_seconds
        self._on_elicit = on_elicit
        self._on_url = on_url
        self._on_sample = on_sample
        self._roots = list(roots) if roots is not None else None
        self._on_log = on_log
        self._on_change = on_change
        self._on_lost = on_lost
        self._is_closing = False
        self._log_level = log_level
        self._ids = itertools.count(1)
        self._lock = threading.Lock()
        self._calls: dict[tuple[bool, str | int], _Call] = {}
        self._subscriptions: dict[tuple[bool, str | int], Subscription] = {}
        self._param_headers: dict[str, dict[str, tuple[str, ...]]] = {}
        #: Why this client cannot be used now.
        self._closed: str | None = _NOT_CONNECTED
        self.era = versions.MODERN
        self.protocol_version = versions.LATEST_MODERN
        self.server_info: dict[str, Any] = {}
        self.capabilities: dict[str, Any] = {}
        self.instructions: str | None = None
        #: What else the server has said about itself, under ``_meta``.
        self.server_meta: dict[str, Any] = {}
        link.on_message = self._receive
        link.on_closed = self._link_closed
        link.on_quiet = self._lost
        link.is_waiting = self._is_waiting

    # -- ways to reach a server ------------------------------------------

    @classmethod
    def stdio(
        cls,
        command: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        cwd: str | None = None,
        stderr: Any = None,
        **options: Any,
    ) -> Client:
        """Start ``command`` and talk to it over its standard streams."""
        return cls(StdioLink(command, env=env, cwd=cwd, stderr=stderr), **options)

    @classmethod
    def unix(cls, path: str, **options: Any) -> Client:
        return cls(UnixLink(path), **options)

    @classmethod
    def http(
        cls,
        url: str,
        *,
        token: str | None = None,
        headers: Mapping[str, str] | None = None,
        **options: Any,
    ) -> Client:
        from .http_link import HttpLink

        link = HttpLink(url, token=token, headers=headers)
        client = cls(link, **options)
        link.param_headers = lambda tool: client._param_headers.get(tool, {})
        return client

    @classmethod
    def in_process(cls, server: Server, **options: Any) -> Client:
        """Talk to a started server in this process."""
        return cls(MemoryLink(server), **options)

    # -- opening and closing ---------------------------------------------

    def __enter__(self) -> Client:
        self.connect()
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    async def __aenter__(self) -> AsyncClient:
        from ..aio import AsyncClient

        self._async = AsyncClient(self)
        await self._async.connect()
        return self._async

    async def __aexit__(self, *_: object) -> None:
        await self._async.close()

    def connect(self) -> Client:
        """Open the connection and agree on a protocol version."""
        if self._closed is not _NOT_CONNECTED:
            raise ClientError(self._closed or "the client is connected already")
        self._closed = None
        try:
            self._link.open()
        except BaseException:
            self._closed = _NOT_CONNECTED
            raise
        try:
            self._negotiate()
        except BaseException:
            self.close()
            raise
        return self

    def close(self) -> None:
        self._is_closing = True
        if self._closed is None:
            for subscription in list(self._subscriptions.values()):
                subscription.close()
        self._link.close()

    @property
    def is_open(self) -> bool:
        """Whether the server can be reached, as far as is known without asking."""
        return self._closed is None

    def _negotiate(self) -> None:
        wanted = self._protocol
        if wanted in versions.LEGACY_VERSIONS or wanted == "legacy":
            self._initialize(wanted if wanted != "legacy" else versions.LATEST_LEGACY)
            return
        if wanted in versions.MODERN_VERSIONS:
            self.protocol_version = wanted
        elif wanted not in ("auto", "modern"):
            raise ClientError(f"unknown protocol version {wanted!r}")
        try:
            limit = min(self._timeout, self._discover_seconds)
            found = self.request("server/discover", {}, timeout=limit)
        except RpcError as exc:
            if exc.code == jsonrpc.UNSUPPORTED_PROTOCOL_VERSION:
                data = exc.data if isinstance(exc.data, dict) else {}
                offered = data.get("supported") or []
                legacy = [v for v in versions.LEGACY_VERSIONS if v in offered]
                if wanted == "auto" and legacy:
                    self._initialize(legacy[0])
                    return
                raise ClientError(f"no common protocol version; the server has {offered}") from exc
            if wanted != "auto":
                raise
            _log.debug("no server/discover (%s); trying the older handshake", exc)
            self._initialize(versions.LATEST_LEGACY)
            return
        except ClientError as exc:
            # Old servers may stay silent or refuse the request as malformed.
            # Without access, though, the older handshake would fail as well.
            if wanted != "auto" or self._closed is not None or exc.status in (401, 403, 0):
                raise
            _log.debug("no server/discover (%s); trying the older handshake", exc)
            self._initialize(versions.LATEST_LEGACY)
            return
        offered = found.get("supportedVersions") or []
        if not any(version in offered for version in versions.MODERN_VERSIONS):
            self._initialize(next((v for v in versions.LEGACY_VERSIONS if v in offered), ""))
            return
        self.capabilities = found.get("capabilities") or {}
        self.instructions = found.get("instructions")
        self.server_meta = versions.raw_meta(found)
        self.server_info = self.server_meta.get(versions.META_SERVER_INFO) or {}
        self._link.negotiated(self.protocol_version, legacy=False)

    def _initialize(self, version: str) -> None:
        self.era = versions.LEGACY
        params = {
            "protocolVersion": version or versions.LATEST_LEGACY,
            "capabilities": self._own_capabilities(),
            "clientInfo": {"name": self._name, "version": self._version},
        }
        answer = self.request("initialize", params)
        agreed = answer.get("protocolVersion")
        if agreed not in versions.LEGACY_VERSIONS:
            raise ClientError(f"the server insists on protocol version {agreed!r}")
        self.protocol_version = agreed
        self.capabilities = answer.get("capabilities") or {}
        self.instructions = answer.get("instructions")
        self.server_info = answer.get("serverInfo") or {}
        self.server_meta = versions.raw_meta(answer)
        self._link.negotiated(agreed, legacy=True)
        self.notify("notifications/initialized")
        if self._log_level is not None and "logging" in self.capabilities:
            self.request("logging/setLevel", {"level": self._log_level})

    def _own_capabilities(self) -> dict[str, Any]:
        capabilities: dict[str, Any] = {}
        modes = (("form", self._on_elicit), ("url", self._on_url))
        elicitation: dict[str, Any] = {name: {} for name, answer in modes if answer is not None}
        if elicitation:
            capabilities["elicitation"] = elicitation
        if self._on_sample is not None:
            capabilities["sampling"] = {}
        if self._roots is not None:
            capabilities["roots"] = {}
        return capabilities

    # -- requests --------------------------------------------------------

    def request(
        self,
        method: str,
        params: Mapping[str, Any] | None = None,
        *,
        timeout: float | None = None,
        on_progress: Progress | None = None,
        cancel: CancelToken | None = None,
        clock: Clock | None = None,
        on_input: OnInput | None = None,
        capabilities: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Send a request and return its result.

        Raises :class:`~hallway.errors.RpcError` if the server answers with an
        error, and :class:`ClientError` if it does not answer in time. If the
        server needs input, the handlers given to the client are asked and the
        request is repeated.

        The last three are for those who pass on requests: ``clock`` measures the
        time, ``on_input`` finds the answers for this request in its own way, and
        ``capabilities`` says to a modern server what can be asked.
        """
        extra: dict[str, Any] = {}
        for _round in range(MAX_ROUNDS):
            result = self._request_once(
                method,
                {**(params or {}), **extra},
                timeout,
                on_progress,
                cancel,
                clock=clock,
                capabilities=capabilities,
            )
            kind = result.get("resultType", "complete")
            if kind == "complete":
                return result
            if kind != "input_required":
                raise ClientError(f"the server sent an unknown kind of result: {kind!r}")
            if on_input is not None:
                extra = on_input(result)
                continue
            requests = result.get("inputRequests") or {}
            extra = {"inputResponses": {key: self._answer(req) for key, req in requests.items()}}
            if not requests:
                extra = {}
            if "requestState" in result:
                extra["requestState"] = result["requestState"]
        raise ClientError(f"{method} still needs input after {MAX_ROUNDS} rounds")

    def _request_once(
        self,
        method: str,
        params: dict[str, Any],
        timeout: float | None,
        on_progress: Progress | None,
        cancel: CancelToken | None,
        *,
        clock: Clock | None = None,
        capabilities: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if cancel is not None:
            cancel.raise_if_cancelled()
        request_id = next(self._ids)
        call = _Call(on_progress)
        key = jsonrpc.id_key(request_id)
        with self._lock:
            if self._closed is not None:
                raise _unsent(self._closed)
            self._calls[key] = call
        limit = self._timeout if timeout is None else timeout
        remove = None
        try:
            try:
                progress = on_progress is not None
                self._send(self._build(request_id, method, params, progress, capabilities))
            except TransportError as exc:
                raise _unsent(self._closed or str(exc)) from exc
            if cancel is not None:
                # Not any earlier: a server ignores the end of what it does not know yet.
                remove = cancel.on_cancel(lambda: self._give_up(request_id))
            if not call.wait(limit, clock):
                self._give_up(request_id)
                raise ClientError(f"{method} was not answered within {limit:g} s")
        finally:
            if remove is not None:
                remove()
            with self._lock:
                self._calls.pop(key, None)
        if cancel is not None and cancel.cancelled:
            cancel.raise_if_cancelled()
        reply = call.reply
        assert reply is not None
        if "error" in reply:
            raise _to_error(reply["error"])
        result = reply.get("result")
        if not isinstance(result, dict):
            raise ClientError(f"the server answered {method} without a result object")
        return result

    def _build(
        self,
        request_id: str | int,
        method: str,
        params: dict[str, Any],
        progress: bool,
        capabilities: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        meta = dict(params.get("_meta") or {})
        if self.era == versions.MODERN:
            if capabilities is None:
                capabilities = self._own_capabilities()
            meta[versions.META_PROTOCOL_VERSION] = self.protocol_version
            meta[versions.META_CLIENT_INFO] = {"name": self._name, "version": self._version}
            meta[versions.META_CLIENT_CAPABILITIES] = capabilities
            if self._log_level is not None:
                meta[versions.META_LOG_LEVEL] = self._log_level
        if progress:
            meta["progressToken"] = request_id
        if meta:
            params = {**params, "_meta": meta}
        return jsonrpc.request(request_id, method, params)

    def _send(self, message: dict[str, Any]) -> None:
        self._link.send(jsonrpc.encode(message), message)

    def notify(self, method: str, params: Mapping[str, Any] | None = None) -> None:
        self._send(jsonrpc.notification(method, dict(params) if params else None))

    def _give_up(self, request_id: str | int) -> None:
        """Tell the server that a request is no longer needed."""
        with self._lock:
            call = self._calls.get(jsonrpc.id_key(request_id))
        try:
            if not self._link.cancel(request_id):
                self.notify("notifications/cancelled", {"requestId": request_id})
        except TransportError:
            pass
        if call is not None:
            call.finish(transport_failure(request_id, "the request was cancelled"))

    # -- convenience -----------------------------------------------------

    def _list(self, method: str, field: str) -> list[dict[str, Any]]:
        """Fetch all pages of a list."""
        items: list[dict[str, Any]] = []
        cursor: str | None = None
        for _page in range(1000):
            page = self.request(method, {"cursor": cursor} if cursor is not None else {})
            items += page.get(field) or []
            cursor = page.get("nextCursor")
            if cursor is None:
                return items
        raise ClientError(f"{method} has more than 1000 pages")

    def list_tools(self) -> list[dict[str, Any]]:
        tools = self._list("tools/list", "tools")
        if not self._link.per_request:
            return tools
        # Over HTTP some parameters are repeated in headers. Tools that
        # declare this wrongly must be left out.
        from ..registry.headers import InvalidHeaderMapping, header_parameters

        usable = []
        for tool in tools:
            try:
                self._param_headers[tool["name"]] = header_parameters(tool.get("inputSchema"))
            except InvalidHeaderMapping as exc:
                _log.warning("ignored tool %s: %s", tool.get("name"), exc)
            else:
                usable.append(tool)
        return usable

    def call_tool(
        self,
        name: str,
        arguments: Mapping[str, Any] | None = None,
        *,
        max_text: int | None = None,
        **options: Any,
    ) -> dict[str, Any]:
        """Run a tool. Check ``isError`` in the result: tools report problems there.

        ``max_text`` tells a Hallway server for how many characters there is room.
        """
        params: dict[str, Any] = {"name": name, "arguments": dict(arguments or {})}
        if max_text is not None:
            params["_meta"] = {versions.META_MAX_TEXT: max_text}
        try:
            return self.request("tools/call", params, **options)
        except RpcError as exc:
            if exc.code != jsonrpc.HEADER_MISMATCH:
                raise
        # The tool wants some parameters repeated in headers, and we have not
        # seen its description yet, or an old one.
        self.list_tools()
        return self.request("tools/call", params, **options)

    def list_resources(self) -> list[dict[str, Any]]:
        return self._list("resources/list", "resources")

    def list_resource_templates(self) -> list[dict[str, Any]]:
        return self._list("resources/templates/list", "resourceTemplates")

    def read_resource(self, uri: str, **options: Any) -> list[dict[str, Any]]:
        contents = self.request("resources/read", {"uri": uri}, **options).get("contents")
        return contents if isinstance(contents, list) else []

    def list_prompts(self) -> list[dict[str, Any]]:
        return self._list("prompts/list", "prompts")

    def get_prompt(
        self, name: str, arguments: Mapping[str, str] | None = None, **options: Any
    ) -> dict[str, Any]:
        params = {"name": name, "arguments": dict(arguments or {})}
        return self.request("prompts/get", params, **options)

    def complete(
        self,
        ref: Mapping[str, Any],
        argument: str,
        value: str,
        context: Mapping[str, str] | None = None,
    ) -> list[str]:
        params: dict[str, Any] = {"ref": dict(ref), "argument": {"name": argument, "value": value}}
        if context:
            params["context"] = {"arguments": dict(context)}
        completion = self.request("completion/complete", params).get("completion") or {}
        return list(completion.get("values") or [])

    def ping(self) -> None:
        """Check that the server responds."""
        if self.era == versions.LEGACY:
            self.request("ping")
        else:
            self.request("server/discover")

    def listen(
        self,
        *,
        tools: bool = False,
        prompts: bool = False,
        resources: bool = False,
        uris: Iterable[str] = (),
        timeout: float | None = None,
        on_event: Callable[[str, dict[str, Any]], object] | None = None,
        on_end: Callable[[Exception | None], object] | None = None,
    ) -> Subscription:
        """Subscribe to changes (modern servers only).

        With ``on_event(method, params)``, nobody has to wait for them. It runs on
        the thread of the connection, so it must be quick and must not use the client.
        The same is true for ``on_end``, which learns why the subscription has ended.
        """
        if self.era != versions.MODERN:
            raise ClientError("this server is too old for subscriptions/listen; use on_change")
        wanted: dict[str, Any] = {}
        if tools:
            wanted["toolsListChanged"] = True
        if prompts:
            wanted["promptsListChanged"] = True
        if resources:
            wanted["resourcesListChanged"] = True
        uris = list(uris)
        if uris:
            wanted["resourceSubscriptions"] = uris
        subscription = Subscription(self, f"listen-{next(self._ids)}", on_event, on_end)
        with self._lock:
            if self._closed is not None:
                raise ClientError(self._closed)
            self._subscriptions[jsonrpc.id_key(subscription.id)] = subscription
        self._send(
            self._build(subscription.id, "subscriptions/listen", {"notifications": wanted}, False)
        )
        subscription._wait_until_open(self._timeout if timeout is None else timeout)
        return subscription

    # -- incoming messages, on the link's thread -------------------------

    def _receive(self, data: bytes) -> None:
        try:
            message = jsonrpc.decode(data)
            kind = jsonrpc.classify(message)
        except RpcError as exc:
            _log.warning("ignored a message that is not valid: %s", exc)
            return
        if kind == jsonrpc.RESPONSE:
            self._receive_response(message)
        elif kind == jsonrpc.NOTIFICATION:
            self._receive_notification(message["method"], message.get("params") or {})
        else:
            # May take long, e.g. when a person has to answer.
            threading.Thread(target=self._serve, args=(message,), daemon=True).start()

    def _receive_response(self, message: dict[str, Any]) -> None:
        request_id = message.get("id")
        if not jsonrpc.is_request_id(request_id):
            _log.warning("the server reported an error: %s", message.get("error"))
            return
        key = jsonrpc.id_key(request_id)
        with self._lock:
            call = self._calls.get(key)
            subscription = self._subscriptions.pop(key, None) if call is None else None
        if call is not None:
            call.finish(message)
        elif subscription is not None:
            error = message.get("error")
            subscription._end(_to_error(error) if error is not None else None)

    def _receive_notification(self, method: str, params: dict[str, Any]) -> None:
        if method == "notifications/progress":
            token = params.get("progressToken")
            if not jsonrpc.is_request_id(token):
                return
            with self._lock:
                call = self._calls.get(jsonrpc.id_key(token))
            if call is not None and call.on_progress is not None and not call.done.is_set():
                self._guard(
                    call.on_progress,
                    params.get("progress"),
                    params.get("total"),
                    params.get("message"),
                )
            return
        if method == "notifications/message":
            if self._on_log is not None:
                self._guard(self._on_log, params)
            return
        subscription_id = versions.raw_meta(params).get(versions.META_SUBSCRIPTION_ID)
        if jsonrpc.is_request_id(subscription_id):
            with self._lock:
                subscription = self._subscriptions.get(jsonrpc.id_key(subscription_id))
            if subscription is not None:
                subscription._deliver(method, params)
            return
        if method == "notifications/cancelled":
            self._subscription_cancelled(params.get("requestId"))
        elif self._on_change is not None:
            self._guard(self._on_change, method, params)

    def _subscription_cancelled(self, request_id: Any) -> None:
        """On a shared stream the server announces the end of a subscription."""
        if jsonrpc.is_request_id(request_id):
            with self._lock:
                subscription = self._subscriptions.pop(jsonrpc.id_key(request_id), None)
            if subscription is not None:
                subscription._end(ClientError("the server ended the subscription"))

    @staticmethod
    def _guard(function: Callable[..., object], *args: Any) -> None:
        try:
            function(*args)
        except Exception:
            _log.exception("a client callback failed")

    def _serve(self, message: dict[str, Any]) -> None:
        """Answer a request that a legacy server sent to us."""
        try:
            if message["method"] == "ping":
                value: dict[str, Any] = {}
            else:
                value = self._answer(message)
            reply = jsonrpc.result(message["id"], value)
        except RpcError as exc:
            reply = jsonrpc.error(message["id"], exc)
        except Exception as exc:
            _log.exception("answering %s failed", message["method"])
            reply = jsonrpc.error(message["id"], RpcError(jsonrpc.INTERNAL_ERROR, str(exc)))
        try:
            self._send(reply)
        except TransportError as exc:
            _log.debug("cannot answer the server: %s", exc)

    def _answer(self, request: dict[str, Any]) -> dict[str, Any]:
        method = request.get("method")
        params = request.get("params") or {}
        if method == "elicitation/create":
            answer = self._on_url if params.get("mode") == "url" else self._on_elicit
            if answer is not None:
                return answer(params)
        if method == "sampling/createMessage" and self._on_sample is not None:
            return self._on_sample(params)
        if method == "roots/list" and self._roots is not None:
            return {"roots": self._roots}
        raise RpcError(jsonrpc.METHOD_NOT_FOUND, f"this client does not support {method}")

    def _link_closed(self, reason: str) -> None:
        with self._lock:
            if self._closed is None:
                self._closed = reason
            calls = list(self._calls.items())
            subscriptions = list(self._subscriptions.values())
            self._subscriptions.clear()
        for (_, request_id), call in calls:
            call.finish(transport_failure(request_id, reason, 0))
        for subscription in subscriptions:
            subscription._end(ClientError(reason))
        self._lost(reason)

    def _is_waiting(self, request_id: str | int) -> bool:
        with self._lock:
            call = self._calls.get(jsonrpc.id_key(request_id))
        return call is not None and not call.done.is_set()

    def _lost(self, problem: str) -> None:
        if self._on_lost is not None and not self._is_closing:
            self._guard(self._on_lost, problem)


class Subscription:
    """An open ``subscriptions/listen`` request.

    Iterate over it, or call :meth:`get`, to receive ``(method, params)``
    pairs. Iteration ends when the server closes the subscription properly and
    raises :class:`ClientError` if it was lost.
    """

    def __init__(
        self,
        client: Client,
        request_id: str,
        on_event: Callable[[str, dict[str, Any]], object] | None = None,
        on_end: Callable[[Exception | None], object] | None = None,
    ) -> None:
        self.id = request_id
        self._on_event = on_event
        self._on_end = on_end
        #: The part of the request that the server agreed to.
        self.honored: dict[str, Any] = {}
        self.closed = False
        self.error: Exception | None = None
        self._client = client
        self._open = threading.Event()
        # Not a queue.SimpleQueue: in Python 3.10, its get(timeout=0) can block.
        self._news = threading.Condition()
        self._events: collections.deque[tuple[str, dict[str, Any]]] = collections.deque()

    def _wait_until_open(self, timeout: float) -> None:
        if not self._open.wait(timeout):
            self.close()
            raise ClientError(f"the subscription was not acknowledged within {timeout:g} s")
        if self.error is not None:
            raise self.error

    def _deliver(self, method: str, params: dict[str, Any]) -> None:
        if method == "notifications/subscriptions/acknowledged":
            honored = params.get("notifications")
            self.honored = honored if isinstance(honored, dict) else {}
            self._open.set()
        elif self._on_event is not None:
            self._client._guard(self._on_event, method, params)
        else:
            with self._news:
                self._events.append((method, params))
                self._news.notify()

    def _end(self, error: Exception | None) -> None:
        with self._news:
            if self.closed:
                return
            self.closed = True
            self.error = error
            self._news.notify_all()
        self._open.set()
        if self._on_end is not None:
            self._client._guard(self._on_end, error)

    def get(self, timeout: float | None = None) -> tuple[str, dict[str, Any]] | None:
        """The next event, or ``None`` on timeout or after the end."""
        with self._news:
            self._news.wait_for(lambda: self._events or self.closed, timeout)
            return self._events.popleft() if self._events else None

    def __iter__(self) -> Iterator[tuple[str, dict[str, Any]]]:
        while True:
            event = self.get()
            if event is None:
                if self.error is not None:
                    raise self.error
                return
            yield event

    def close(self) -> None:
        if self.closed:
            return
        with self._client._lock:
            self._client._subscriptions.pop(jsonrpc.id_key(self.id), None)
        self._client._give_up(self.id)
        self._end(None)

    def __enter__(self) -> Subscription:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


def _unsent(problem: str) -> ClientError:
    error = ClientError(problem)
    error.unsent = True
    return error


def _to_error(error: Any) -> RpcError | ClientError:
    if not isinstance(error, dict):
        return ClientError("the server sent a malformed error")
    code, data = error.get("code"), error.get("data")
    message = str(error.get("message", "unknown error"))
    if isinstance(data, dict) and TRANSPORT_KEY in data:
        problem = ClientError(message)
        problem.status = data[TRANSPORT_KEY]
        return problem
    return RpcError(code if isinstance(code, int) else jsonrpc.INTERNAL_ERROR, message, data)
