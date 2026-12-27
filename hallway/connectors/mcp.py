"""Another MCP server, whose tools, resources and prompts are offered here as well.

The settings are those that other programs have in their ``mcpServers``, so an entry
can be copied as it is. The other server runs only while somebody uses it, because
a program that waits in the background is something that Android likes to end.
"""

from __future__ import annotations

import collections
import os
import subprocess
import threading
from typing import Annotated, Any, Literal

from ..client.client import Client, ClientError
from ..client.links import StdioLink, UnixLink
from ..errors import ConfigError, HallwayError, NotFound, RpcError, ToolError, TransportError
from ..kit.hints import Field
from ..kit.item import Item
from ..protocol import jsonrpc, versions
from ..registry.definitions import PROMPT, RESOURCE, TEMPLATE, TOOL, DefinitionError
from . import VIA_VARIABLE, foreign
from .base import Connector
from .relay import Relay

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable

    from ..client.client import Subscription
    from ..client.links import Link
    from ..kit.context import Context
    from ..server.context import RequestContext

    Object = dict[str, Any]

#: A server may take this long to say who it is. Some are downloaded first.
_HELLO_SECONDS = 300.0
#: A program that has not answered the question of today's protocol after this time is
#: asked in the old way.
_DISCOVER_SECONDS = 30.0
#: So many servers may start each other, one after the other.
_MAX_CHAIN = 4
#: How long a program may take to end by itself. Then it is told to, and then made to.
_EXIT_SECONDS = 1.5
#: Pause before its lists are read once more. Some servers report a change whenever
#: somebody has looked at them.
_RENEW_SECONDS = 1.0
#: Resources in the list. Others can still be read, if somebody knows their address.
_MAX_RESOURCES = 200
#: Addresses that tools have mentioned lately.
_MAX_MENTIONED = 1000
#: What belongs to many servers, so it says nothing about where a resource is.
_COMMON_SCHEMES = ("file", "http", "https", "data")
#: How many of the last lines of a program explain why it has ended.
_LAST_LINES = 6
_OLD_TRANSPORT = (
    "the old transport of 2024 with two addresses (HTTP+SSE) is not supported. Most servers "
    "also have an address for the current one, which usually ends with /mcp"
)
#: Where missing programs come from in Termux.
_PACKAGES = {
    **dict.fromkeys(("node", "npx", "npm"), "nodejs-lts"),
    **dict.fromkeys(("uv", "uvx"), "uv"),
    **dict.fromkeys(("python", "python3"), "python"),
}


class McpServer(Connector):
    """Another MCP server: a program, a socket, or an address in the local network."""

    limits_itself = True
    timeout = 60.0
    idle_seconds = 60.0
    start_seconds = 60.0

    command: Annotated[
        str | list[str] | None, Field("The program, such as python or npx, if it is one")
    ] = None
    args: Annotated[list[str], Field("The arguments of the program")] = []
    env: Annotated[dict[str, str], Field("Variables for the program, such as a password")] = {}
    cwd: Annotated[str, Field("The folder in which it runs")] = "~"
    url: Annotated[
        str | None, Field("Its address, such as http://192.168.1.5:8765/mcp, if it has one")
    ] = None
    headers: Annotated[dict[str, str], Field("Sent with every request, such as a password")] = {}
    socket: Annotated[str | None, Field("The socket on which it listens, if it has one")] = None
    type: Annotated[
        Literal["stdio", "http", "streamable-http", "streamableHttp", "sse", "unix"] | None,
        Field("How to talk to it. The other settings say that already"),
    ] = None
    protocol: Annotated[
        str, Field("The version of the protocol, if it does not work to try them out")
    ] = "auto"
    #: What other programs call the address.
    serverUrl: str | None = None
    httpUrl: str | None = None

    def __init__(self, **settings: Any) -> None:
        super().__init__(**settings)
        self.url = self.url or self.serverUrl or self.httpUrl
        ways = [name for name in ("command", "url", "socket") if getattr(self, name)]
        if len(ways) != 1:
            raise ConfigError("needs one of command, url and socket")
        if self.type == "sse":
            raise ConfigError(_OLD_TRANSPORT)
        self._client: Client | None = None
        self._link: Link | None = None
        self._relay = Relay("", None)
        self._lock = threading.Lock()
        self._subscription: Subscription | None = None
        self._followed: set[str] = set()
        self._mentioned: collections.OrderedDict[str, None] = collections.OrderedDict()
        self._is_outdated = self._is_renewing = False
        #: What was said about its definitions already.
        self._complaints: set[str] = set()

    # -- the connection ----------------------------------------------------

    def open(self) -> None:
        self._relay = Relay(self.name, self.timeout)
        self._followed = set()
        with self._lock:
            # What changes until the lists have been read is only noted for now.
            self._is_outdated, self._is_renewing = False, True
        self._client = client = self._connect()
        self._refuse_myself(client)
        self._listen(client, set())
        self.offer(self._listing(client))
        with self._lock:
            self._is_renewing = is_outdated = self._is_outdated
        if is_outdated:
            self._renew_soon()

    def close(self) -> None:
        self._relay.close()
        client, self._client, self._subscription = self._client, None, None
        if client is not None:
            client.close()

    def is_alive(self) -> bool:
        client, link = self._client, self._link
        if isinstance(link, StdioLink) and (not link.process or link.process.poll() is not None):
            return False
        return client is not None and client.is_open

    def is_needed(self) -> bool:
        return self._relay.is_waiting

    def facts(self) -> Object:
        client, link = self._client, self._link
        if client is None:
            return {}
        info = client.server_info
        name = " ".join(str(info[key]) for key in ("name", "version") if info.get(key))
        found: Object = {"server": name} if name else {}
        if isinstance(link, StdioLink) and link.process is not None:
            found["process"] = link.process.pid
        return {**found, "protocol": client.protocol_version}

    def _connect(self) -> Client:
        """Find out what it speaks. What has worked the last time comes first."""
        if self.protocol != "auto":
            ways = [self.protocol]
        elif self.notes.get("era") == versions.LEGACY:
            ways = [versions.LEGACY, "auto"]
        else:
            # Some old programs end if the first message is not the one they expect.
            ways = ["auto", versions.LEGACY]
        first: ToolError | None = None
        for protocol in ways:
            link = self._link = self._make_link()
            client = self._make_client(link, protocol)
            forget = self._end.on_cancel(link.close)
            try:
                client.connect()
            except (ClientError, RpcError, TransportError) as exc:
                self._end.raise_if_cancelled()
                first = first or ToolError(_why_not(link, exc))
                if isinstance(exc, TransportError) or getattr(exc, "status", None) in (401, 403):
                    break  # it would not work in another way either
                continue
            finally:
                forget()
            self.notes["era"] = client.era
            return client
        assert first is not None
        raise first

    def _make_link(self) -> Link:
        if self.command:
            command = _command(self.command, self.args)
            env = {**self.env, VIA_VARIABLE: ",".join(self._chain())}
            return _ProgramLink(command, env, _folder(self.cwd), self.log.debug)
        if self.url:
            return _local_link(self.name, self.url, self.headers)
        from ..device.paths import expand_path

        assert self.socket is not None
        return UnixLink(expand_path(self.socket))

    def _make_client(self, link: Link, protocol: str) -> Client:
        is_program = isinstance(link, StdioLink)
        ask = self._answer
        client = Client(
            link,
            name="hallway",
            timeout=max(_HELLO_SECONDS, self.timeout or 0.0),
            protocol=protocol,
            discover_seconds=_DISCOVER_SECONDS if is_program else 20.0,
            on_elicit=lambda params: ask("elicitation/create", params),
            on_url=lambda params: ask("elicitation/create", params),
            on_sample=lambda params: ask("sampling/createMessage", params),
            on_change=self._notified,
            on_lost=self.lost,
        )
        if hasattr(link, "param_headers"):
            link.param_headers = lambda tool: client._param_headers.get(tool, {})
        return client

    def _answer(self, method: str, params: Object) -> Object:
        """A legacy server wants to know something."""
        return self._relay.question(method, params)

    def _chain(self) -> list[str]:
        """This server, and those that have started it. Raises :class:`ToolError`."""
        chain = [each for each in os.environ.get(VIA_VARIABLE, "").split(",") if each]
        mine = self._my_id()
        if mine in chain or len(chain) >= _MAX_CHAIN:
            raise ToolError("it is not started, because these servers start each other in circles")
        return [*chain, mine]

    def _my_id(self) -> str:
        return self.server.identity() if self.server is not None else ""

    def _refuse_myself(self, client: Client) -> None:
        if client.server_meta.get(versions.META_ID) == self._my_id():
            raise ToolError("that is this server itself")

    # -- what it offers ----------------------------------------------------

    def _listing(self, client: Client) -> list[Item]:
        """Everything that the server has, with an item for each."""
        has = client.capabilities
        everything = not has  # it does not say, so ask
        lists: list[tuple[str, str, Callable[[], list[Object]]]] = []
        if "tools" in has or everything:
            lists.append((TOOL, "name", client.list_tools))
        if "resources" in has or everything:
            lists.append((RESOURCE, "uri", client.list_resources))
            lists.append((TEMPLATE, "uriTemplate", client.list_resource_templates))
        if "prompts" in has or everything:
            lists.append((PROMPT, "name", client.list_prompts))
        found: dict[tuple[str, str], Item] = {}
        for kind, field, read in lists:
            try:
                given = read()
            except RpcError as exc:
                if exc.code != jsonrpc.METHOD_NOT_FOUND:
                    self.log.warning("cannot list its %ss: %s", kind, exc.message)
                continue
            if kind == RESOURCE and len(given) > _MAX_RESOURCES:
                self.log.info("lists only %d of %d resources", _MAX_RESOURCES, len(given))
                given = given[:_MAX_RESOURCES]
            for each in given:
                item = self._item(kind, field, each, "completions" in has)
                if item is not None:
                    found.setdefault((kind, item.key), item)
        return list(found.values())

    def _item(self, kind: str, field: str, given: Object, completes: bool) -> Item | None:
        client = self._client
        assert client is not None
        if versions.raw_meta(given).get(versions.META_BRIDGE) is True:
            return None  # we have one like this for all resources
        via = foreign.passed(given)
        if self._my_id() in via:
            return None  # we have it already, and it only makes a detour
        theirs = client.server_meta.get(versions.META_ID)
        if isinstance(theirs, str):
            via = [theirs, *via]
        try:
            definition = foreign.definition(kind, given, via)
        except DefinitionError as exc:
            name = str(given.get(field)) if isinstance(given, dict) else "something"
            if name not in self._complaints:  # once is enough, not after every change
                self._complaints.add(name)
                self.log.warning("%s cannot be used: %s", name, exc)
            return None
        return _KINDS[kind](self, definition, field, str(given[field]), completes)

    def unlisted(self, uri: str) -> Item | None:
        scheme = uri.partition(":")[0].lower()
        if uri not in self._mentioned and (scheme in _COMMON_SCHEMES or not self._uses(scheme)):
            return None
        return _RemoteResource(self, {"uri": uri, "name": uri}, "uri", uri, False)

    def _uses(self, scheme: str) -> bool:
        """Whether resources of this server begin with this."""
        entries = self._plug.entries() if self._plug is not None else []
        return any(
            entry.kind in (RESOURCE, TEMPLATE) and entry.key.lower().startswith(f"{scheme}:")
            for entry in entries
        )

    def mention(self, uris: list[str]) -> None:
        """Remember addresses from a result. Somebody may want to read them."""
        with self._lock:
            for uri in uris:
                self._mentioned[uri] = None
                self._mentioned.move_to_end(uri)
            while len(self._mentioned) > _MAX_MENTIONED:
                self._mentioned.popitem(last=False)

    # -- changes -------------------------------------------------------------

    def _listen(self, client: Client, uris: set[str]) -> None:
        """Ask a modern server to report changes. Legacy ones do so without asking."""
        if client.era != versions.MODERN:
            return
        tools, prompts, resources = (
            bool((client.capabilities.get(name) or {}).get("listChanged"))
            for name in ("tools", "prompts", "resources")
        )
        before, self._subscription = self._subscription, None
        if uris or tools or prompts or resources:
            try:
                self._subscription = client.listen(
                    tools=tools,
                    prompts=prompts,
                    resources=resources,
                    uris=sorted(uris),
                    timeout=20.0,
                    on_event=self._notified,
                    on_end=lambda problem: self._listening_ended(client, problem),
                )
            except (ClientError, RpcError, TransportError) as exc:
                self.log.info("it does not report changes: %s", exc)
        if before is not None:
            before.close()

    def _listening_ended(self, client: Client, problem: Exception | None) -> None:
        """Also runs if we have ended it ourselves, for one with other resources."""
        if problem is not None and client is self._client and client.is_open:
            self.lost(str(problem))

    def follow(self, uris: set[str]) -> None:
        client = self._client
        if client is None or not (client.capabilities.get("resources") or {}).get("subscribe"):
            return
        before, self._followed = self._followed, uris
        if client.era == versions.MODERN:
            self._listen(client, uris)
            return
        for uri in uris - before:
            client.request("resources/subscribe", {"uri": uri})
        for uri in before - uris:
            client.request("resources/unsubscribe", {"uri": uri})

    def _notified(self, method: str, params: Object) -> None:
        """On the thread of the connection, which must not wait for an answer."""
        if method == "notifications/resources/updated":
            if isinstance(params.get("uri"), str):
                self.updated(params["uri"])
        elif method.endswith("/list_changed"):
            with self._lock:
                self._is_outdated = True
                if self._is_renewing:
                    return
                self._is_renewing = True
            self._renew_soon()

    def _renew_soon(self) -> None:
        threading.Thread(target=self._renew, name=f"list {self.name}", daemon=True).start()

    def _renew(self) -> None:
        """Read the lists again, until nothing has changed in the meantime."""
        while True:
            with self._lock:
                client = self._client
                if not self._is_outdated or client is None:
                    self._is_renewing = False
                    return
                self._is_outdated = False
            try:
                self.offer(self._listing(client))
            except HallwayError as exc:
                self.log.info("cannot read its lists again: %s", exc)
            self._end.wait(_RENEW_SECONDS)

    # -- passing on ----------------------------------------------------------

    def send(
        self, method: str, params: Object, request: RequestContext, *, is_harmless: bool = True
    ) -> Object:
        """Pass a request on, and return what the other server answers.

        If the connection breaks, it is sent again, but only if nothing can happen
        twice: because it ``is_harmless``, or because it has not arrived.
        """
        for is_last in (False, True):
            client, link = self._client, self._link
            if client is None or link is None:
                raise ToolError(f"{self.name} is just being closed. Try again.")
            try:
                return self._relay.send(client, method, params, request)
            except ClientError as exc:
                request.cancel.raise_if_cancelled()
                is_lost = exc.unsent or (exc.status == 0 and is_harmless)
                if exc.status == 404 and client.era == versions.LEGACY:
                    is_lost = True  # it has forgotten our session
                problem = _why(link, exc)
                if is_last or not is_lost or self._plug is None:
                    raise ToolError(f"{self.name}: {problem}") from None
                self.log.info("%s. Connecting again", problem)
                self._replace(client)
        raise AssertionError

    def _replace(self, client: Client) -> None:
        """Connect again, unless another call has done so already."""
        assert self._plug is not None
        self._plug.renew(lambda: self._client is client)

    def complete(self, ref: Object, params: Object, request: RequestContext) -> Object:
        """Ask for suggestions. They are not worth an error."""
        question: Object = {
            "ref": ref,
            "argument": {"name": params["argument"], "value": params["value"]},
        }
        if params.get("arguments"):
            question["context"] = {"arguments": params["arguments"]}
        try:
            found = self.send("completion/complete", question, request).get("completion") or {}
        except (RpcError, ToolError) as exc:
            self.log.debug("no suggestions: %s", exc)
            return {"values": [], "ranked": True}
        values = found.get("values")
        good = [str(each) for each in values] if isinstance(values, list) else []
        return {"values": good, "ranked": True}


# -- the things that it offers ----------------------------------------------


class _Remote(Item):
    """Something that belongs to the other server."""

    def __init__(
        self, server: McpServer, definition: Object, field: str, name: str, completes: bool
    ) -> None:
        self._server = server
        self._definition = definition
        self._field = field
        #: What it is called over there.
        self._name = name
        self._completes = completes

    @property
    def key(self) -> str:
        return str(self._definition[self._field])

    @property
    def uri(self) -> str:
        return self.key

    @property
    def read_only(self) -> bool:
        return (self._definition.get("annotations") or {}).get("readOnlyHint") is True

    def definition(self) -> Object:
        return self._definition

    @property
    def is_harmless(self) -> bool:
        """Whether nothing bad can happen if it is done twice."""
        return True

    def _send(self, method: str, params: Object, context: Context) -> Object:
        from ..kit.inline import request_of

        request = request_of(context)
        return self._server.send(method, params, request, is_harmless=self.is_harmless)


class _RemoteTool(_Remote):
    kind = TOOL

    @property
    def is_harmless(self) -> bool:
        hints = self._definition.get("annotations") or {}
        return self.read_only or hints.get("idempotentHint") is True

    def handle(self, params: Object, context: Context) -> Object:
        question: Object = {"name": self._name, "arguments": params}
        question["_meta"] = {versions.META_MAX_TEXT: context.max_text}
        try:
            result = self._send("tools/call", question, context)
        except RpcError as exc:
            if exc.code == jsonrpc.MISSING_CLIENT_CAPABILITY:
                raise  # our client can do something about it
            raise ToolError(exc.message) from None
        found = foreign.tool_result(result)
        self._server.mention(foreign.links_in(found["content"]))
        return found


class _RemoteResource(_Remote):
    kind = RESOURCE

    def handle(self, params: Object, context: Context) -> Object:
        uri = params["uri"]
        try:
            result = self._send("resources/read", {"uri": uri}, context)
        except RpcError as exc:
            if exc.code in (jsonrpc.INVALID_PARAMS, jsonrpc.LEGACY_RESOURCE_NOT_FOUND):
                raise NotFound(exc.message) from None
            if exc.code == jsonrpc.MISSING_CLIENT_CAPABILITY:
                raise
            raise ToolError(exc.message) from None
        given = result.get("contents")
        pieces = [foreign.piece(each, uri) for each in given] if isinstance(given, list) else []
        found: Object = {"contents": [each for each in pieces if each is not None]}
        if isinstance(result.get("ttlMs"), int) and result["ttlMs"] >= 0:
            found["ttlMs"] = result["ttlMs"]
        return found


class _RemoteTemplate(_RemoteResource):
    kind = TEMPLATE

    def extra(self) -> Object:
        from ..protocol.uri_template import Template

        return {"asks": list(Template(self.key).names)} if self._completes else {}

    def complete(self, params: Object, context: Context) -> Object:
        from ..kit.inline import request_of

        ref = {"type": "ref/resource", "uri": self._name}
        return self._server.complete(ref, params, request_of(context))


class _RemotePrompt(_Remote):
    kind = PROMPT

    def extra(self) -> Object:
        names = [each["name"] for each in self._definition.get("arguments", ())]
        return {"asks": names} if self._completes and names else {}

    def handle(self, params: Object, context: Context) -> Object:
        arguments = {name: str(value) for name, value in params["arguments"].items()}
        question: Object = {"name": self._name}
        if arguments:
            question["arguments"] = arguments
        try:
            result = self._send("prompts/get", question, context)
        except RpcError as exc:
            if exc.code == jsonrpc.MISSING_CLIENT_CAPABILITY:
                raise
            raise ToolError(exc.message) from None
        given = result.get("messages")
        messages = [part for each in given for part in foreign.message(each)] if given else []
        self._server.mention(foreign.links_in([each["content"] for each in messages]))
        found: Object = {"messages": messages}
        if isinstance(result.get("description"), str):
            found["description"] = result["description"]
        return found

    def complete(self, params: Object, context: Context) -> Object:
        from ..kit.inline import request_of

        ref = {"type": "ref/prompt", "name": self._name}
        return self._server.complete(ref, params, request_of(context))


_KINDS: dict[str, type[_Remote]] = {
    TOOL: _RemoteTool,
    RESOURCE: _RemoteResource,
    TEMPLATE: _RemoteTemplate,
    PROMPT: _RemotePrompt,
}


# -- ways to reach it --------------------------------------------------------


class _ProgramLink(StdioLink):
    """Starts a program. Remembers its last words, to explain why it has ended."""

    def __init__(
        self,
        command: list[str],
        env: dict[str, str],
        cwd: str,
        log: Callable[[str, str], object],
    ) -> None:
        from ..config import own_environment

        super().__init__(
            command,
            env=env,
            inherit=own_environment(),
            cwd=cwd,
            stderr=subprocess.PIPE,
            exit_seconds=_EXIT_SECONDS,
            own_session=True,
        )
        self._log = log
        self._listener: threading.Thread | None = None
        self.last_lines: collections.deque[str] = collections.deque(maxlen=_LAST_LINES)

    def open(self) -> None:
        deliver = self.on_message

        def receive(line: bytes) -> None:
            # Some programs greet whoever has started them.
            if line.lstrip()[:1] in (b"{", b"["):
                deliver(line)
            else:
                self._keep(line)

        self.on_message = receive
        super().open()
        self._listener = threading.Thread(target=self._read_messages, daemon=True)
        self._listener.start()

    def _keep(self, line: bytes) -> None:
        text = line.decode("utf-8", "replace").strip()
        if text:
            self.last_lines.append(text[:500])
            self._log("%s", text[:2000])

    def _read_messages(self) -> None:
        assert self.process is not None
        assert self.process.stderr is not None
        with self.process.stderr as pipe:
            rest = b""
            while True:
                try:
                    data = os.read(pipe.fileno(), 65536)
                except OSError:
                    break
                *lines, rest = (rest + data).split(b"\n")
                for line in [*lines, rest] if not data else lines:
                    self._keep(line)
                if not data:
                    break
                rest = rest[-65536:]

    def last_words(self) -> str:
        """Why it has ended, or an empty text if it has not."""
        process = self.process
        if process is None:
            return ""
        try:
            code = process.wait(0.2)  # it may be just about to
        except subprocess.TimeoutExpired:
            return ""
        if self._listener is not None:
            self._listener.join(0.5)
        how = f"was ended by signal {-code}" if code < 0 else f"has ended ({code})"
        lines = "\n".join(self.last_lines)
        return f"the program {how}" + (f": {lines}" if lines else "")


def _command(command: str | list[str], args: list[str]) -> list[str]:
    """The program and its arguments. Raises :class:`ToolError` if there is none."""
    from ..device import programs
    from .program import at_home

    if isinstance(command, str):
        words = [command]
        if " " in command.strip() and not args and not os.path.exists(at_home(command)):
            import shlex

            words = shlex.split(command)
    else:
        words = command
    words = [at_home(word) for word in (*words, *args)]
    found = programs.find(words[0])
    if found is None:
        from ..device.paths import is_termux

        package = _PACKAGES.get(words[0])
        hint = f". Install it with: pkg install {package}" if package and is_termux() else ""
        raise ToolError(f"there is no program {words[0]}{hint}")
    return [found, *words[1:]]


def _folder(cwd: str) -> str:
    from ..device.paths import expand_path

    folder = expand_path(cwd)
    if not os.path.isdir(folder):
        raise ToolError(f"there is no folder {cwd}")
    return folder


def _local_link(name: str, url: str, headers: dict[str, str]) -> Link:
    """A link over HTTP that refuses to leave the local network."""
    import http.client

    from ..client.http_link import HttpLink
    from ..device.service import LocalService

    service = LocalService(name, url.partition("?")[0], headers)

    class LocalLink(HttpLink):
        def _prepare(self) -> http.client.HTTPConnection:
            try:
                return service.connect(self._connect_seconds)
            except ToolError as exc:
                raise TransportError(str(exc)) from None

    return LocalLink(url, headers=headers)


def _why_not(link: Link, exc: Exception) -> str:
    """What to say if there is no connection in the first place."""
    if getattr(exc, "status", None) not in (200, 404, 405):
        return _why(link, exc)
    # Something is there, but it does not know what we want.
    if getattr(link, "url", "").partition("?")[0].rstrip("/").endswith("/sse"):
        return _OLD_TRANSPORT
    return f"there is no MCP server at this address, which usually ends with /mcp ({exc})"


def _why(link: Link, exc: Exception) -> str:
    """What to say about a connection that does not work."""
    if isinstance(link, _ProgramLink):
        words = link.last_words()
        if words:
            return words
    status = getattr(exc, "status", None)
    if status in (401, 403):
        return f"it refuses access. Maybe it wants a password under headers ({exc})"
    return str(exc)
