"""The server in the background, seen from the inside.

It starts again when settings change that it can only read at the start, when it
gets the signal SIGHUP, and when ``hallway restart`` asks for it. For this, the
process replaces its program by a new one. That frees all the memory that has
gathered, and also uses a new version of the framework.
"""

from __future__ import annotations

import json
import os
import time

from .. import config, log
from ..app import Hallway
from ..device import termux
from ..errors import HallwayError, RpcError, ToolError
from ..home import Home
from ..protocol import jsonrpc
from . import READY_VARIABLE, REFRESH, RESTART, STATUS, command
from .lock import Lock, holder
from .logfile import LogFile, is_standard_error

TYPE_CHECKING = False
if TYPE_CHECKING:
    from typing import Any, NoReturn

    from ..server.context import RequestContext

_log = log.get("background")

#: Set if this process has taken the wake lock.
_AWAKE_VARIABLE = "HALLWAY_AWAKE"
_LOCAL_CONNECTIONS = ("unix", "memory", "stdio")
#: How often to look whether the home is still there.
LOOK_SECONDS = 600.0


def run(path: str | None = None, *, level: str | None = None) -> int:
    """Be the server in the background until somebody stops it.

    ``path`` is its home, and ``level`` how much to log, instead of what the
    settings say. Service managers such as runit and systemd can use this, too.
    """
    report = _Report()
    try:
        home = Home(path)
        home.create()
        lock = Lock(home.lock)
        if not lock.acquire():
            other = holder(home.lock)
            raise HallwayError(f"the server is running already (process {other})")
        daemon = _Daemon(home, lock, level, report)
    except BaseException as exc:
        report.failed(exc)
        raise
    return daemon.run()


class _Daemon:
    def __init__(self, home: Home, lock: Lock, level: str | None, report: _Report) -> None:
        self._home = home
        self._lock = lock
        self._level = level
        self._report = report
        self._starts_again = False
        self._since = time.time()
        # Without somebody at a terminal, a hangup is a request to start again.
        self._is_service = not os.isatty(0)
        _bury_children()
        if is_standard_error(home.log):
            log.configure(sink=LogFile(home.log))
        self.app = app = Hallway.from_home(home.path)
        assert app.manifest is not None
        self._settings = settings = app.manifest.config["background"]
        log.configure(level or settings["log"])
        app.manifest.on_outdated = self._outdated
        server = app.server
        server.method(STATUS, self._status)
        server.method(RESTART, self._restart)
        server.method(REFRESH, self._refresh)
        self._http = None
        from ..transport.unix import UnixTransport

        self._socket = server.add_transport(UnixTransport(home.socket))
        if settings["http"] is not False:
            port = None if settings["http"] is True else settings["http"]
            token = home.read_token() if settings["password"] else None
            # Apps on the phone can still use the socket if the port is taken.
            self._http = app.http(port, token=token, allow_anonymous=token is None, required=False)
        server.observe(self._happened)

    def run(self) -> int:
        try:
            code = self.app.server.run(on_signal=self._signal)
        except BaseException as exc:
            self._report.failed(exc)
            raise
        if self._starts_again:
            if self._lock.is_there():
                self._replace()
            # Its settings are gone, too. With the usual ones, it would make a new home.
            _log.warning("not starting again (%s was deleted)", self._home.path)
        if os.environ.pop(_AWAKE_VARIABLE, None):
            self._call_termux("termux-wake-unlock")
        _log.info("stopped")
        self._lock.release()
        return code

    # -- events ----------------------------------------------------------

    def _happened(self, event: str, data: dict[str, Any]) -> None:
        if event == "state" and data["state"] == "running":
            _log.info("running as process %d", os.getpid())
            self._report.done()
            self.app.server.reactor.call(self._look)
            if self._settings["wake_lock"]:
                self.app.server.pool.submit(self._stay_awake)

    def _look(self) -> None:
        """End if somebody has deleted the home.

        Nobody could reach this server any more, or stop it with ``hallway stop``. It would
        only need memory, and it may keep the phone awake.
        """
        if self._lock.is_there():
            self.app.server.reactor.later(LOOK_SECONDS, self._look)
        else:
            _log.warning("stopping (%s was deleted)", self._home.path)
            self.app.server.request_stop("its home was deleted")

    def _stay_awake(self) -> None:
        if _AWAKE_VARIABLE not in os.environ and self._call_termux("termux-wake-lock"):
            os.environ[_AWAKE_VARIABLE] = "1"

    @staticmethod
    def _call_termux(name: str) -> bool:
        if termux.program(name) is None:
            return False
        try:
            termux.call(name, seconds=10)
        except ToolError as exc:
            _log.warning("%s", exc)
            return False
        return True

    def _signal(self, name: str) -> bool:
        if name == "SIGHUP" and self._is_service:
            self._start_again(name)
            return True
        # Somebody wants it to stop, even if it is about to start again.
        self._starts_again = False
        _log.info("stopping (%s)", name)
        return False

    def _outdated(self) -> None:
        assert self.app.manifest is not None
        self._start_again(f"changes of {', '.join(self.app.manifest.outdated)}")

    def _start_again(self, reason: str) -> None:
        if not self._starts_again:
            _log.info("starting again (%s)", reason)
            self._starts_again = True
            self.app.server.request_stop("starting again")

    def _replace(self) -> NoReturn:
        """Become a new process with the same number."""
        environment = config.own_environment()
        self._lock.hand_over(environment)
        level = ["--log", self._level] if self._level else []
        arguments = command(self._home, "--foreground", *level)
        os.execve(arguments[0], arguments, environment)

    # -- methods of its own ------------------------------------------------

    @staticmethod
    def _check(ctx: RequestContext, method: str) -> None:
        """Only programs of the same user may ask for this, not whoever knows the port."""
        if ctx.connection.name not in _LOCAL_CONNECTIONS:
            raise RpcError(jsonrpc.METHOD_NOT_FOUND, f"Method not found: {method}")

    def _restart(self, ctx: RequestContext, params: dict[str, Any]) -> dict[str, Any]:
        self._check(ctx, RESTART)
        self._start_again("on request")
        return {}

    def _refresh(self, ctx: RequestContext, params: dict[str, Any]) -> dict[str, Any]:
        """Ask a connector what it offers now."""
        self._check(ctx, REFRESH)
        try:
            self.app.connectors.refresh(str(params.get("name")))
        except HallwayError as exc:
            raise RpcError(jsonrpc.INTERNAL_ERROR, str(exc)) from None
        return {}

    def _status(self, ctx: RequestContext, params: dict[str, Any]) -> dict[str, Any]:
        """Also makes the server look at its settings."""
        self._check(ctx, STATUS)
        from .. import __version__
        from ..sandbox.limits import resident_kb

        app = self.app
        registry, manifest, server = app.registry, app.manifest, app.server
        assert manifest is not None
        if self._http is not None and self._http.token is not None:
            self._http.token = self._home.read_token()  # there may be a new one
        registry.refresh(force=True)
        known = registry.status()
        problems = {**manifest.problems, **app.connectors.problems(), **known["errors"]}
        for transport, problem in server.transport_problems.items():
            problems[transport.name] = problem
        return {
            "pid": os.getpid(),
            "version": __version__,
            "since": self._since,
            "endpoints": [transport.endpoint() for transport in server.open_transports],
            "password": self._http is not None and self._http.token is not None,
            "offers": {
                kind: known[kind]
                for kind in ("tools", "resources", "templates", "prompts", "handlers")
            },
            # Without the one that is asking, and without the handlers at work.
            "clients": sum(c.principal != "events" for c in set(server.connections)) - 1,
            "memory_kb": resident_kb(),
            "processes": [
                {**each, "memory_kb": resident_kb(each["pid"])} for each in app.sandbox.status()
            ],
            "power": None if app.governor is None else app.governor.status(),
            "connectors": app.connectors.status(),
            "problems": problems,
            "starting_again": manifest.outdated,
        }


class _Report:
    """Tells the process that started this one how it went."""

    def __init__(self) -> None:
        text = os.environ.pop(READY_VARIABLE, "")
        self._fd = int(text) if text.isdigit() else None

    def done(self) -> None:
        self._send({"pid": os.getpid()})

    def failed(self, exc: BaseException) -> None:
        if isinstance(exc, (HallwayError, OSError)):
            self._send({"error": str(exc)})

    def _send(self, message: dict[str, Any]) -> None:
        if self._fd is not None:
            fd, self._fd = self._fd, None
            try:
                os.write(fd, json.dumps(message).encode())
                os.close(fd)
            except OSError:
                pass  # nobody waits for it any more


def _bury_children() -> None:
    """Forget the processes of the program that this one has replaced."""
    try:
        while os.waitpid(-1, os.WNOHANG)[0]:
            pass
    except ChildProcessError:
        pass
