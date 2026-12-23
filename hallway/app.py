"""A server with everything in place, for applications and for the command line."""

from __future__ import annotations

import os

from . import __version__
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
    from collections.abc import Callable, Iterable
    from typing import Any, TypeVar, overload

    from .client import Client
    from .device.model import LocalModel
    from .server.core import Limits

    Function = TypeVar("Function", bound=Callable[..., Any])

DEFAULT_HOME = "~/.hallway"


class Home:
    """The directory in which a server keeps its files."""

    def __init__(self, path: str | None = None) -> None:
        chosen = path or os.environ.get("HALLWAY_HOME") or DEFAULT_HOME
        self.path = os.path.abspath(os.path.expanduser(chosen))
        #: Python files that offer tools, resources and prompts.
        self.plugins = os.path.join(self.path, "plugins")
        #: Text files that are prompts.
        self.prompts = os.path.join(self.path, "prompts")
        #: One directory per plugin, for the plugin's own files.
        self.data = os.path.join(self.path, "data")
        self.registry = os.path.join(self.path, "registry.db")
        self.socket = os.path.join(self.path, "server.sock")
        self.token = os.path.join(self.path, "token")

    def create(self) -> None:
        """Make sure that it exists. Nobody else may look into it."""
        os.makedirs(self.path, mode=0o700, exist_ok=True)
        for path in (self.plugins, self.prompts, self.data):
            os.makedirs(path, mode=0o700, exist_ok=True)

    def read_token(self) -> str:
        """The password for HTTP clients. Invented on first use."""
        try:
            with open(self.token, encoding="ascii") as file:
                return file.read().strip()
        except FileNotFoundError:
            self.create()
            token = os.urandom(16).hex()
            fd = os.open(self.token, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with open(fd, "w", encoding="ascii") as file:
                file.write(token + "\n")
            return token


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
    :attr:`resources` and :attr:`prompts`.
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
        **tool_options: Any,
    ) -> None:
        """
        ``plugins`` and ``prompts`` are more folders with plugins and with
        prompts. ``model`` is a language model that answers the steps of prompts
        and what tools ask: the address of a llama-server, or a
        :class:`LocalModel`. ``builtin`` adds the tools ``now`` and
        ``calculate``. ``resource_tools`` lets clients that only know tools read
        resources too. ``tool_options`` are those of :class:`Tools`, such as
        ``max_text`` and ``calls_per_minute``.
        """
        self.home = None if home is None else Home(home)
        self.server = Server(
            name,
            version,
            title=title,
            description=description,
            instructions=instructions,
            limits=limits,
        )
        self.registry = Registry(None if self.home is None else self.home.registry)
        self.server.mount(self.registry)
        self.sandbox = sandbox or Sandbox()
        folders = [os.path.abspath(os.path.expanduser(path)) for path in plugins]
        texts = [os.path.abspath(os.path.expanduser(path)) for path in prompts]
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
        if model is not None:
            if isinstance(model, str):
                from .device.model import LocalModel

                model = LocalModel(model)
            self.server.mount(model)
        self.server.mount(Completion(self.registry))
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

    # -- running ---------------------------------------------------------

    def start(self) -> None:
        """Start serving. Add transports to :attr:`server` before."""
        if self.home is not None:
            self.home.create()
        self.server.start()

    def stop(self) -> None:
        self.server.stop()

    def __enter__(self) -> Hallway:
        self.start()
        return self

    def __exit__(self, *_: object) -> None:
        self.stop()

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

    def client(self, **options: Any) -> Client:
        """A client inside this process, to use as a context manager."""
        from .client import Client

        return Client.in_process(self.server, **options)
