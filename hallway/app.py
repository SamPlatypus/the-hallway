"""A server with everything in place, for applications and for the command line."""

from __future__ import annotations

import os

from . import __version__
from .chat.approval import ChatSettings
from .connectors.manager import Connectors
from .device import owner
from .device.governor import Governor
from .device.paths import expand_path
from .events.bus import EventBus
from .home import Home
from .prompts.bridge import PromptTools
from .prompts.feature import Prompts
from .registry.completion import Completion
from .registry.registry import Registry
from .resources.bridge import ResourceTools
from .resources.feature import Resources
from .resources.sharing import Sharing
from .sandbox.pool import Sandbox
from .server.core import Server
from .tools.feature import Tools

TYPE_CHECKING = False
if TYPE_CHECKING:
    from asyncio import AbstractEventLoop
    from collections.abc import Callable, Iterable
    from typing import Any, TypeVar, overload

    from .client import Client
    from .config import Config
    from .device.model import LocalModel
    from .manifest import Manifest
    from .server.core import Limits
    from .transport.http import HttpTransport

    Function = TypeVar("Function", bound=Callable[..., Any])


class Hallway:
    """An MCP server that is ready to use.

    ::

        app = Hallway("my-phone", home="~/.hallway")

        @app.tool(read_only=True)
        def add(a: float, b: float) -> float:
            \"\"\"Adds two numbers.\"\"\"
            return a + b

        if __name__ == "__main__":
            app.run()

    With a ``home`` directory it also offers the plugins and prompts in there,
    and remembers what the user has switched off. With :attr:`share`, clients can
    read files, databases and more. The parts can be changed before the server
    starts: :attr:`server`, :attr:`registry`, :attr:`sandbox`, :attr:`tools`,
    :attr:`resources`, :attr:`prompts`, :attr:`events`, :attr:`connectors` and
    :attr:`governor`.
    """

    def __init__(
        self,
        name: str = "hallway",
        version: str = __version__,
        *,
        home: str | None = None,
        plugins: Iterable[str] = (),
        prompts: Iterable[str] = (),
        model: str | LocalModel | None = None,
        builtin: bool = False,
        resource_tools: bool = True,
        title: str | None = None,
        description: str | None = None,
        instructions: str | Callable[[], str | None] | None = None,
        limits: Limits | None = None,
        sandbox: Sandbox | None = None,
        governor: Governor | bool = True,
        ask_by_notification: bool = True,
        **tool_options: Any,
    ) -> None:
        """
        ``plugins`` and ``prompts`` are more folders with plugins and with
        prompts. ``model`` is a language model that answers the steps of prompts
        and what tools ask: the address of a llama-server, or a
        :class:`LocalModel`. ``builtin`` adds the tools ``now`` and
        ``calculate``. ``resource_tools`` lets clients that only know tools read
        resources too. ``governor`` goes easy on a phone whose battery or memory is
        running out. ``ask_by_notification`` shows the question of a tool as a
        notification of the phone if the client cannot ask the user.
        ``tool_options`` are those of :class:`Tools`, such as ``max_text`` and
        ``calls_per_minute``.
        """
        self.home = None if home is None else Home(home)
        self.server = Server(
            name,
            version,
            title=title,
            description=description,
            instructions=instructions,
            limits=limits,
            secret=None if self.home is None else self.home.read_secret,
            identity=None if self.home is None else self.home.read_identity,
        )
        self.ask_by_notification(ask_by_notification)
        self.registry = Registry(None if self.home is None else self.home.registry)
        self.server.mount(self.registry)
        self.sandbox = sandbox or Sandbox()
        #: Watches battery and memory, unless it was not wanted.
        self.governor = governor if isinstance(governor, Governor) else None
        if governor is True:
            self.governor = Governor()
        if self.governor is not None:
            self.governor.sandbox = self.sandbox
            self.server.mount(self.governor)
        folders = [os.path.abspath(expand_path(path)) for path in plugins]
        texts = [os.path.abspath(expand_path(path)) for path in prompts]
        data_dir = ""
        if self.home is not None:
            folders.insert(0, self.home.plugins)
            texts.insert(0, self.home.prompts)
            data_dir = os.path.join(self.home.data, "_app")
        self._add_folders(folders, texts)
        self.tools = Tools(self.registry, **{"data_dir": data_dir, **tool_options})
        self.server.mount(self.tools)
        self.resources = Resources(self.registry, data_dir=data_dir)
        self.server.mount(self.resources)
        if resource_tools:
            self.server.mount(ResourceTools(self.resources, max_text=self.tools.max_text))
        self.prompts = Prompts(self.registry, max_text=self.tools.max_text, data_dir=data_dir)
        self.server.mount(self.prompts)
        self.server.mount(PromptTools(self.prompts, max_text=self.tools.max_text))
        self.server.mount(Completion(self.registry))
        #: Tells everybody what has happened.
        self.events = EventBus(
            self.registry,
            None if self.home is None else self.home.events,
            timeout=tool_options.get("timeout", 30.0),
            data_dir=data_dir,
            resources=self.resources,
        )
        #: What is plugged in: other servers, programs, devices.
        self.connectors = Connectors(
            self.registry,
            self.events,
            self.resources,
            kinds_folder="" if self.home is None else self.home.connectors,
            data="" if self.home is None else os.path.join(self.home.data, "_connectors"),
        )
        # In this order, so that nobody misses the first event of a connector, or the last.
        self.server.mount(self.events)
        self.server.mount(self.connectors)
        #: The language model that answers the steps of prompts, if there is one.
        self.model: LocalModel | None = None
        self.use_model(model)
        #: What ``config.json`` says, if this server follows it.
        self.manifest: Manifest | None = None
        #: What the language model may do in a chat. See :mod:`hallway.chat`.
        self.chat = ChatSettings()
        #: Shares folders, databases, web services and facts about the phone.
        self.share = Sharing(
            self.tools,
            self.resources,
            keep=os.path.join(data_dir, "replaced files") if data_dir else "",
            closed=[*([] if self.home is None else [self.home.path]), *folders, *texts],
            data="" if self.home is None else self.home.data,
        )
        if builtin:
            from .tools import builtin as tools

            self.tools.add(*tools.TOOLS)

    @staticmethod
    def from_home(
        home: str | None = None,
        *,
        adjust: Callable[[Config], object] | None = None,
        **options: Any,
    ) -> Hallway:
        """A server that does what ``config.json`` in its home says.

        That is what the ``hallway`` command runs. If the file changes, so does
        the server. ``options`` are those of this class, and count more than the
        file. ``adjust`` may change the settings whenever they were read. What
        cannot be shared at the moment is in ``app.manifest.problems``.
        """
        from .manifest import build

        return build(home, adjust=adjust, **options)

    def ask_by_notification(self, wanted: bool = True) -> None:
        """Whether the owner of the phone answers what a client cannot ask."""
        self.server.owner = owner if wanted else None

    def use_model(self, model: str | LocalModel | None) -> None:
        """Let another language model answer the steps of prompts, or none at all."""
        from .server import inner

        if isinstance(model, str):
            from .device.model import LocalModel

            model = LocalModel(model)
        self.model = model
        if model is None:
            self.server.offers.pop(inner.MODEL, None)
        else:
            model.install(self.server)

    def language_model(self) -> LocalModel:
        """The model for a chat: :attr:`model`, or else the one at the usual address."""
        from .device.model import LocalModel

        if self.model is not None:
            return self.model
        if self.manifest is not None and self.home is not None:
            from .manifest import model_of

            return model_of(self.manifest.config, self.home)
        return LocalModel()

    def _add_folders(self, plugins: list[str], prompts: list[str]) -> None:
        if plugins:
            from .sandbox.plugins import PluginFolder

            data = None if self.home is None else self.home.data
            for path in plugins:
                self.registry.add_folder(PluginFolder(path, data=data, sandbox=self.sandbox))
        if prompts:
            from .prompts.files import PromptFolder

            for path in prompts:
                self.registry.add_folder(PromptFolder(path))

    if TYPE_CHECKING:

        @overload
        def tool(self, function: Function, /) -> Function: ...
        @overload
        def tool(self, /, **options: Any) -> Callable[[Function], Function]: ...
        def tool(self, function: Any = None, /, **options: Any) -> Any: ...

    else:

        def tool(self, function=None, /, **options):
            """Offer a function as a tool. The options are those of :class:`Tool`.

            It runs inside this process, so it can use everything the
            application has, and nothing protects the application from it.
            """
            from .tools.tool import FunctionTool

            def decorate(function):
                self.tools.add(FunctionTool(function, **options))
                return function

            return decorate if function is None else decorate(function)

    if TYPE_CHECKING:

        def resource(self, uri: str, /, **options: Any) -> Callable[[Function], Function]: ...

    else:

        def resource(self, uri, /, **options):
            """Offer what a function returns as a resource.

            ``uri`` is its address, or a template such as ``notes://{name}``. The
            options are those of :class:`Resource`.
            """
            from .resources.resource import FunctionResource

            def decorate(function):
                self.resources.add(FunctionResource(uri, function, **options))
                return function

            return decorate

    if TYPE_CHECKING:

        @overload
        def prompt(self, function: Function, /) -> Function: ...
        @overload
        def prompt(self, /, **options: Any) -> Callable[[Function], Function]: ...
        def prompt(self, function: Any = None, /, **options: Any) -> Any: ...

    else:

        def prompt(self, function=None, /, **options):
            """Offer what a function returns as a prompt.

            The options are those of :class:`Prompt`. For a prompt that is only a
            text, use ``app.prompts.add(TextPrompt(name, text))``.
            """
            from .prompts.prompt import FunctionPrompt

            def decorate(function):
                self.prompts.add(FunctionPrompt(function, **options))
                return function

            return decorate if function is None else decorate(function)

    if TYPE_CHECKING:

        def on(self, *events: str, **options: Any) -> Callable[[Function], Function]: ...

    else:

        def on(self, *events, **options):
            """Call a function whenever something happens: ``@app.on("lamp.*")``.

            The options are those of :func:`hallway.on`. Send events with
            ``app.events.emit("lamp.on", room="kitchen")``.
            """
            from .events.handler import Handler

            def decorate(function):
                self.events.add(Handler(function, events, **options))
                return function

            return decorate

    # -- running ---------------------------------------------------------

    def start(self) -> None:
        """Start serving. Add transports to :attr:`server` before."""
        self._start(None)

    def _start(self, loop: AbstractEventLoop | None) -> None:
        if self.home is not None:
            self.home.create()
        self.server.start(loop)

    def stop(self) -> None:
        self.server.stop()

    def __enter__(self) -> Hallway:
        self.start()
        return self

    def __exit__(self, *_: object) -> None:
        self.stop()

    async def __aenter__(self) -> Hallway:
        """Start serving without blocking the event loop.

        The ``async`` functions of the application run in this loop then, so they can
        use whatever it has. See :mod:`hallway.aio`.
        """
        from .aio import running_loop, to_the_end

        loop = running_loop()
        await to_the_end(lambda: self._start(loop), undo=self.stop)
        return self

    async def __aexit__(self, *_: object) -> None:
        from .aio import to_the_end

        await to_the_end(self.stop)

    def run(self, *, reload_on_hangup: bool = False) -> int:
        """Serve until a signal arrives or the client is gone.

        Without any transport, the client is the program that started this one.
        """
        if self.home is not None:
            self.home.create()
        if not self.server.transports:
            from .transport.stdio import StdioTransport

            self.server.add_transport(StdioTransport())
        return self.server.run(reload_on_hangup=reload_on_hangup)

    def http(
        self, port: int | None = None, *, required: bool = True, **options: Any
    ) -> HttpTransport:
        """Let other apps on this device connect. Call it before the server starts.

        They find MCP at ``/mcp``, plain addresses for everything else at
        ``/api``, and at ``/v1`` a language model that uses the tools of this
        server. The options are those of :class:`HttpTransport`: at least a
        ``token``, or ``allow_anonymous=True``. If it is not ``required``, the
        server also starts if the port is taken.
        """
        from .chat.completions import ChatApi
        from .events.http import EventApi
        from .transport.http import DEFAULT_PORT, HttpTransport
        from .transport.rest import RestApi

        transport = HttpTransport(port=DEFAULT_PORT if port is None else port, **options)
        api = RestApi(self.registry)
        EventApi(self.events).install(api)
        api.install(transport)
        ChatApi(self).install(transport)
        self.server.add_transport(transport, required=required)
        return transport

    def client(self, **options: Any) -> Client:
        """A client inside this process, to use as a context manager."""
        from .client import Client

        return Client.in_process(self.server, **options)
