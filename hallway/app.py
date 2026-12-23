"""A server with everything in place, for applications and for the command line."""

from __future__ import annotations

import os

from . import __version__
from .registry.registry import Registry
from .sandbox.pool import Sandbox
from .server.core import Server
from .tools.feature import Tools

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable, Iterable
    from typing import Any, TypeVar, overload

    from .client import Client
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
        #: One directory per plugin, for the plugin's own files.
        self.data = os.path.join(self.path, "data")
        self.registry = os.path.join(self.path, "registry.db")
        self.socket = os.path.join(self.path, "server.sock")
        self.token = os.path.join(self.path, "token")

    def create(self) -> None:
        """Make sure that it exists. Nobody else may look into it."""
        os.makedirs(self.path, mode=0o700, exist_ok=True)
        for path in (self.plugins, self.data):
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

    With a ``home`` directory it also offers the plugins in there, and remembers
    what the user has switched off. Its parts can be changed before it starts:
    :attr:`server`, :attr:`registry`, :attr:`sandbox` and :attr:`tools`.
    """

    def __init__(
        self,
        name: str = "hallway",
        version: str = __version__,
        *,
        home: str | None = None,
        plugins: Iterable[str] = (),
        builtin: bool = False,
        title: str | None = None,
        description: str | None = None,
        instructions: str | Callable[[], str | None] | None = None,
        limits: Limits | None = None,
        sandbox: Sandbox | None = None,
        **tool_options: Any,
    ) -> None:
        """
        ``plugins`` are more folders with plugins. ``builtin`` adds the tools
        ``now`` and ``calculate``. ``tool_options`` are those of :class:`Tools`,
        such as ``max_text`` and ``calls_per_minute``.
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
        if self.home is not None:
            folders.insert(0, self.home.plugins)
            tool_options.setdefault("data_dir", os.path.join(self.home.data, "_app"))
        for folder in folders:
            self._add_folder(folder)
        self.tools = Tools(self.registry, **tool_options)
        self.server.mount(self.tools)
        if builtin:
            from .tools import builtin as tools

            self.tools.add(*tools.TOOLS)

    def _add_folder(self, path: str) -> None:
        from .sandbox.plugins import PluginFolder

        data = None if self.home is None else self.home.data
        self.registry.add_folder(PluginFolder(path, data=data, sandbox=self.sandbox))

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
