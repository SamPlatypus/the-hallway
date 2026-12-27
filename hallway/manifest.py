"""Keeps a server in line with the ``config.json`` in its home.

To the registry this is one more folder to look at. So whenever somebody uses
the server, it notices that the file has changed, and from then on shares what it
says now. What cannot be shared at the moment, such as a folder on a memory card
that is not there yet, is tried again later.
"""

from __future__ import annotations

import json
import os
import time

from . import log
from .config import FIXED, Config, fill_in, keys, load_variables
from .device.paths import shorten
from .errors import ConfigError, HallwayError

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable, Container
    from typing import Any

    from .app import Hallway
    from .device.model import LocalModel
    from .home import Home
    from .registry.registry import Registry

    Stamp = tuple[tuple[int, int, int] | None, ...]

_log = log.get("config")

#: How long to wait before trying again to share what could not be shared.
RETRY_SECONDS = 15.0

_OPTIONS = {
    "folder": ("path", "name", "write", "description"),
    "database": ("path", "name", "description", "tables"),
    "api": ("name", "url", "description", "headers", "endpoints", "only_endpoints"),
    "phone": ("private",),
}


class Shared:
    """Something that is to be shared."""

    __slots__ = ("kind", "name", "options", "problem")

    def __init__(
        self, kind: str, options: dict[str, Any], name: str = "", problem: str = ""
    ) -> None:
        #: ``folder``, ``database``, ``api`` or ``phone``.
        self.kind = kind
        self.options = options
        #: What clients call it. Empty if there is a problem.
        self.name = name
        self.problem = problem

    @property
    def label(self) -> str:
        return str(self.options.get("path") or self.options.get("name") or self.kind)


class Manifest:
    """What ``config.json`` says, and what has become of it."""

    def __init__(
        self,
        app: Hallway,
        home: Home,
        config: Config,
        stamp: Stamp,
        *,
        adjust: Callable[[Config], object] | None = None,
        fixed: Container[str] = (),
    ) -> None:
        #: The last version of the file without a mistake.
        self.config = config
        #: What could not be shared, and why.
        self.problems: dict[str, str] = {}
        #: Settings that have changed since the server started, but which it can
        #: only change by starting again.
        self.outdated: list[str] = []
        #: Called when there are some.
        self.on_outdated: Callable[[], object] | None = None
        self._app = app
        self._home = home
        self._adjust = adjust
        self._fixed = fixed
        self._stamp = stamp
        self._next_try = 0.0
        self._first = _fixed_settings(config)
        #: By everything that the file says about it.
        self._shared: dict[str, Shared] = {}
        #: The other settings that are in use.
        self._used: dict[str, tuple[Any, ...]] = {}

    def __repr__(self) -> str:
        return f"<Manifest {self._home.config}>"

    # -- as a folder of the registry --------------------------------------

    def start(self, registry: Registry) -> None:
        """Called when the server starts."""
        for problem in self.problems.values():
            _log.warning("%s", problem)

    def stop(self) -> None:
        """Called when the server stops."""

    def forget(self) -> None:
        """Try again soon what did not work."""
        self._next_try = 0.0

    def directories(self) -> list[str]:
        """Where a change matters."""
        return [self._home.path]

    def check(self, registry: Registry, *, force: bool = False) -> None:
        """Do what the file says, if it has changed. That takes two calls of ``stat``."""
        stamp = stamp_of(self._home)
        if stamp != self._stamp:
            self._stamp = stamp
            self._read(registry)
        elif not self.problems or (time.monotonic() < self._next_try and not force):
            return
        before = self.problems
        self.apply()
        for name, problem in self.problems.items():
            if before.get(name) != problem:
                _log.warning("%s", problem)

    def _read(self, registry: Registry) -> None:
        path = self._home.config
        try:
            load_variables(self._home.variables)
            config = Config.read(path)
            if self._adjust is not None:
                self._adjust(config)
        except ConfigError as exc:
            registry.report_failure(path, str(exc).removeprefix(f"{shorten(path)}: "))
            return
        registry.withdraw(path)  # it may have had a mistake before
        self.config = config
        now = _fixed_settings(config)
        self.outdated = [key for key, value in now.items() if value != self._first[key]]
        if self.outdated and self.on_outdated is not None:
            self.on_outdated()
        elif self.outdated:
            _log.info("changes of %s need a restart", ", ".join(self.outdated))

    # -- doing what it says ----------------------------------------------

    def apply(self) -> None:
        """Share what the configuration says, and nothing else that it said before."""
        config = self.config
        wanted = {_key(*share): Shared(*share) for share in config.shares()}
        for key, shared in self._shared.items():
            if key in wanted:
                wanted[key] = shared
            elif shared.name:
                self._app.share.remove(shared.name)
        self._shared = wanted
        problems = {}
        for shared in wanted.values():
            if not shared.name:
                try:
                    shared.name = self._share(shared.kind, shared.options)
                    shared.problem = ""
                except (HallwayError, OSError) as exc:
                    shared.problem = problems[shared.label] = str(exc)
        settings: dict[str, tuple[Callable[..., None], tuple[Any, ...]]] = {
            "model": (
                self._set_model,
                (config["model"], config["model_key"], config["model_thinks"]),
            ),
            "builtin": (self._set_builtin, (config["builtin"],)),
            "instructions": (self._set_instructions, (config["instructions"],)),
            "ask_by_notification": (
                self._app.ask_by_notification,
                (config["ask_by_notification"],),
            ),
            "chat": (self._set_chat, (config["chat.system"], config["chat.allow"])),
            "events": (self._set_events, (config["events.share"], config["events.keep"])),
        }
        for name, (change, values) in settings.items():
            if name not in self._fixed and self._used.get(name) != values:
                try:
                    change(*values)
                    self._used[name] = values
                except HallwayError as exc:
                    problems[name] = str(exc)
        if "connectors" not in self._fixed:
            problems.update(self._app.connectors.follow(config["connectors"]))
        self.problems = problems
        self._next_try = time.monotonic() + RETRY_SECONDS

    def shared(self) -> list[Shared]:
        """Everything that is to be shared, in the order of the file."""
        return list(self._shared.values())

    def find(self, kind: str, options: dict[str, Any]) -> Shared | None:
        """What was made of :meth:`Config.add` with the same arguments."""
        wanted = Shared(kind, options).label
        return next((s for s in self.shared() if s.kind == kind and s.label == wanted), None)

    def _share(self, kind: str, options: dict[str, Any]) -> str:
        """Share one thing. Returns the name that it has got."""
        share = self._app.share
        options = {name: value for name, value in options.items() if name in _OPTIONS[kind]}
        if kind == "phone":
            return share.phone(*options["private"]).name
        if kind == "folder":
            return share.folder(**options).name
        if kind == "database":
            return share.database(**options).name
        headers = {name: fill_in(value) for name, value in options.pop("headers", {}).items()}
        return share.api(headers=headers, **options).name

    def _set_model(self, model: str | bool, key: str | None, thinks: bool) -> None:
        self._app.use_model(None if model is False else model_of(self.config, self._home))

    def _set_builtin(self, wanted: bool) -> None:
        from .tools import builtin

        if wanted:
            self._app.tools.add(*builtin.TOOLS)
        elif "builtin" in self._used:
            self._app.tools.remove(*(tool.__name__ for tool in builtin.TOOLS))

    def _set_instructions(self, text: str | None) -> None:
        self._app.server.instructions = text

    def _set_chat(self, system: str | None, allow: bool | list[str]) -> None:
        self._app.chat.follow(self._home)

    def _set_events(self, share: bool | list[str], keep: int) -> None:
        events = self._app.events
        events.log.keep = keep
        if share:
            events.share(*(("*",) if share is True else share))
        else:
            events.unshare()


def model_of(config: Config, home: Home) -> LocalModel:
    """The language model that the settings name, or else the one at the usual address."""
    from .device.model import DEFAULT_URL, LocalModel

    url, key = config["model"], config["model_key"]
    # Others could see a password among the arguments of a program.
    password = fill_in(key) if key else os.environ.get("HALLWAY_MODEL_KEY", "")
    address = url if isinstance(url, str) else DEFAULT_URL
    thinks = bool(config["model_thinks"])
    return LocalModel(address, key=password, key_file=home.model_key, thinks=thinks)


def _key(kind: str, options: dict[str, Any]) -> str:
    return json.dumps([kind, options], sort_keys=True)


def _fixed_settings(config: Config) -> dict[str, Any]:
    return {key: config[key] for key in keys() if key.split(".")[0] in FIXED}


def stamp_of(home: Home) -> Stamp:
    """What changes whenever one of the files does."""
    found: list[tuple[int, int, int] | None] = []
    for path in (home.config, home.variables):
        try:
            status = os.stat(path)
        except OSError:
            found.append(None)
        else:
            found.append((status.st_mtime_ns, status.st_size, status.st_ino))
    return tuple(found)


def build(
    home: str | None = None,
    *,
    adjust: Callable[[Config], object] | None = None,
    **options: Any,
) -> Hallway:
    """See :meth:`Hallway.from_home`."""
    from .app import Hallway
    from .device.governor import Governor
    from .home import Home
    from .sandbox.pool import Sandbox, SandboxLimits

    place = Home(home)
    stamp = stamp_of(place)
    load_variables(place.variables)
    config = Config.read(place.config)
    if adjust is not None:
        adjust(config)
    for name in config.unknown:
        _log.warning("%s: there is no setting %s", shorten(place.config), name)
    limits = config["limits"]
    usual: dict[str, Any] = {
        "name": config["name"],
        "plugins": config["plugins"],
        "prompts": config["prompts"],
        "timeout": limits["timeout"],
        "calls_per_minute": limits["calls_per_minute"],
        "max_text": limits["max_text"],
    }
    if "governor" not in options:
        usual["governor"] = Governor(**config["power"])
    if "sandbox" not in options:
        usual["sandbox"] = Sandbox(
            SandboxLimits(
                call_seconds=limits["timeout"],
                idle_seconds=limits["idle_seconds"],
                max_processes=limits["processes"],
                memory_mb=limits["memory_mb"],
            )
        )
    app = Hallway(home=place.path, **{**usual, **options})
    app.manifest = Manifest(app, place, config, stamp, adjust=adjust, fixed=frozenset(options))
    app.manifest.apply()
    app.registry.add_folder(app.manifest)
    return app
