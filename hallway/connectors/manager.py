"""Keeps connectors plugged in: opens them when somebody needs them, and closes them again."""

from __future__ import annotations

import json
import os
import re
import threading
import time

from .. import log
from ..errors import ConfigError, HallwayError, NotFound, ToolError
from ..kit.inline import InlineTarget
from ..kit.item import finish
from ..registry.definitions import HANDLER, KINDS, PROMPT, RESOURCE, TEMPLATE, TOOL, check
from ..registry.registry import Entry
from ..server.cancel import CancelToken
from ..server.subscriptions import RESOURCES
from . import kinds
from .base import Connector, settings_of, unknown_setting

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable, Iterable
    from typing import Any

    from ..events.bus import EventBus
    from ..kit.item import Item
    from ..registry.registry import Registry
    from ..resources.feature import Resources
    from ..server.core import Server

_log = log.get("connectors")

#: What a connector can be called.
NAME = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9_-]{0,38}[A-Za-z0-9])?")
#: How long to wait before trying again to open what could not be opened. Each
#: time it takes twice as long, up to the second number.
RETRY_SECONDS = 15.0
MAX_RETRY_SECONDS = 300.0
#: The same after :meth:`Connector.watch` has failed. A connection that has worked
#: this long starts from the beginning again.
_PAUSE_SECONDS = 1.0
_STEADY_SECONDS = 60.0
#: How long the server waits for connectors to close when it stops.
CLOSE_SECONDS = 5.0
#: How long :meth:`Connector.watch` has to notice that it is time to stop, before
#: the connection is closed under its feet.
_NOTICE_SECONDS = 0.5
#: What nobody uses is closed after this time if memory is short.
_FRUGAL_SECONDS = 5.0


class _Opening:
    """Somebody is opening a connector, and others are waiting for it."""

    __slots__ = ("_lock", "_waiting", "is_done", "problem")

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._waiting: list[threading.Event] = []
        self.is_done = False
        self.problem = ""

    def finish(self, problem: str) -> None:
        with self._lock:
            self.is_done, self.problem = True, problem
            waiting, self._waiting = self._waiting, []
        for event in waiting:
            event.set()

    def wait(self, seconds: float | None, cancel: CancelToken | None) -> bool:
        """Returns whether it is done. Raises :class:`RequestCancelled`."""
        wake = threading.Event()
        with self._lock:
            if self.is_done:
                return True
            self._waiting.append(wake)
        forget = cancel.on_cancel(wake.set) if cancel is not None else None
        try:
            wake.wait(seconds)
        finally:
            if forget is not None:
                forget()
        if cancel is not None:
            cancel.raise_if_cancelled()
        return self.is_done


class _Target:
    """Stands for one thing that a connector offers. Opens the connector if necessary."""

    __slots__ = ("_kind", "_name", "_plug", "_unlisted")

    def __init__(
        self, plug: Plug, kind: str, key: str, unlisted: InlineTarget | None = None
    ) -> None:
        self._plug = plug
        self._kind = kind
        self._name = key
        #: Does the work if this is not among what the connector lists.
        self._unlisted = unlisted

    @property
    def data_dir(self) -> str:
        return self._plug.folder

    def serve(self, params: Any, request: Any, action: str = "handle") -> dict[str, Any]:
        plug = self._plug
        if action != "handle" and plug.problem and time.monotonic() < plug.next_try:
            # Whoever asks for a list should not have to wait for each broken device.
            raise ToolError(f"{plug.name} cannot be used: {plug.problem}")
        plug.enter(request.cancel)
        try:
            target = plug.targets.get((self._kind, self._name)) or self._unlisted
            if target is None:
                missing = NotFound if self._kind in (RESOURCE, TEMPLATE) else ToolError
                raise missing(f"{plug.name} does not offer {self._name} any more.")
            result: dict[str, Any] = target.serve(params, request, action)
            return result
        finally:
            plug.leave()


class Plug:
    """One connector that is plugged in, and how it is doing."""

    def __init__(
        self,
        manager: Connectors,
        name: str,
        connector: Connector,
        common: kinds.Common,
        *,
        kind: str,
        settings: tuple[dict[str, Any], dict[str, Any]] | None = None,
        fingerprint: str | None = None,
        file: str = "",
    ) -> None:
        if not hasattr(connector, "_added"):
            raise TypeError(f"{type(connector).__name__}.__init__ has to call super().__init__()")
        if connector._plug is not None:
            raise ConfigError(f"{connector!r} is plugged in already")
        self.manager = manager
        self.name = name
        self.kind = kind
        self.connector = connector
        self.common = common
        #: What it was made of, without and with the values of variables.
        self.settings = settings
        #: The home says that it is there, so all servers with this home have it.
        self.is_from_home = False
        #: Changes with everything that could change what it offers.
        self.fingerprint = fingerprint
        #: The user's own file with the class, and what it looked like.
        self.file = file
        self.file_stamp = _stamp(file)
        self.source = f"connector/{name}"
        self.folder = manager.folder_of(name)
        cls = type(connector)
        self._opens = cls.open is not Connector.open
        self._watches = cls.watch is not Connector.watch and connector.watches
        self._closes = cls.close is not Connector.close
        self.follows = cls.follow is not Connector.follow
        #: Does the work for everything that it offers right now, by kind and name.
        self.targets: dict[tuple[str, str], InlineTarget] = {}
        self.is_open = False
        #: Why it could not be opened, or what else is wrong with it.
        self.problem = ""
        #: Nobody knows yet what it offers, because it was never open.
        self.is_unknown = self._opens
        self.next_try = 0.0
        self._pause = RETRY_SECONDS
        #: The same for connections that work, but break again and again.
        self._opened = 0.0
        self._short_pause = _PAUSE_SECONDS
        self._uses = 0
        self._last_used = 0.0
        #: The resources that clients have subscribed to, and those of them that the
        #: connector knows about since it was opened.
        self.followed: set[str] = set()
        self._told: set[str] = set()
        self._telling = threading.Lock()
        self._must_close = False
        #: It has offered something new while it was not open yet.
        self._must_publish = False
        self._is_unplugged = False
        self._opening: _Opening | None = None
        #: Guards the fields. The other one is held while it is opened or closed.
        self._lock = threading.Lock()
        self._turn = threading.Lock()
        self._publishing = threading.RLock()
        self._watcher: threading.Thread | None = None
        #: Closes what was plugged in under this name before.
        self.predecessor: threading.Thread | None = None

        connector.name = name
        connector.log = log.get(name)
        connector._plug = self
        connector._folder = self.folder
        if common.timeout is not None:
            connector.timeout = common.timeout
        if common.idle_seconds is not None:
            connector.idle_seconds = common.idle_seconds or None
        self._marked = connector.items()
        #: What was added before it was plugged in.
        self._first = dict(connector._added)
        self._known: dict[int, tuple[Any, InlineTarget]] = {}

    def __repr__(self) -> str:
        return f"<Plug {self.name}: {self.connector!r}>"

    @property
    def server(self) -> Server | None:
        return self.manager.server

    # -- what it offers ----------------------------------------------------

    def _collect(self) -> list[Entry]:
        """Everything that it offers now, in the form of the registry."""
        entries = []
        targets = {}
        known = {}
        for item in (*self._marked, *self.connector.added()):
            if item.kind in (RESOURCE, TEMPLATE):
                _complete_address(item, self.name)
            definition = self._definition(item.kind, item.definition())
            if definition is None:
                continue
            extra = {**item.extra(), "from_home": True} if self.is_from_home else item.extra()
            entry = Entry(item.kind, check(item.kind, definition), extra=extra)
            _, target = self._known.get(id(item), (None, None))
            if target is None:
                target = self._target_for(item, entry.key)
            known[id(item)] = item, target
            entry.target = _Target(self, item.kind, entry.key)
            entries.append(entry)
            targets[item.kind, entry.key] = target
        self._known, self.targets = known, targets
        return entries

    def _target_for(self, item: Item, key: str) -> InlineTarget:
        seconds = None if self.connector.limits_itself else self.connector.timeout
        return InlineTarget(item, data_dir=self.folder, seconds=seconds, name=key, owner=self.name)

    def unlisted(self, uri: str) -> Entry | None:
        """A resource that the connector knows but does not list."""
        item = None if self.common.resources is False else self.connector.unlisted(uri)
        if item is None:
            return None
        entry = Entry(item.kind, item.definition(), extra=item.extra())
        entry.source = self.source
        entry.target = _Target(self, item.kind, entry.key, self._target_for(item, entry.key))
        return entry

    def _definition(self, kind: str, definition: dict[str, Any]) -> dict[str, Any] | None:
        """How something is offered here, or None if it shall not be."""
        common = self.common
        name = str(definition.get("name", ""))
        if kind == TOOL:
            full = self._full_name(name)
            wanted = common.tools
            is_named = any(each in (common.also or ()) for each in (name, full))
            if name in self.connector.optional and wanted is None and not is_named:
                return None
            if wanted is not None and not is_named:
                chosen = name if name in wanted else full
                if chosen not in wanted:
                    return None
                if isinstance(wanted, dict) and wanted[chosen]:
                    definition = {**definition, "description": wanted[chosen]}
            return {**definition, "name": full}
        if kind == PROMPT:
            return (
                None if common.prompts is False else {**definition, "name": self._full_name(name)}
            )
        if kind == HANDLER:
            return {**definition, "name": f"{self.name}.{name.rpartition('.')[2]}"}
        return None if common.resources is False else definition

    def _full_name(self, name: str) -> str:
        return full_name(self.name, name, self.common.prefix)

    def publish(self) -> None:
        """Show everybody what it offers now. Raises :class:`DefinitionError`."""
        with self._publishing:
            registry = self.manager.registry
            entries = self._collect()
            if self._is_unplugged:
                return
            fingerprint = None if self.is_unknown else self.fingerprint
            notes = dict(self.connector.notes)
            before = registry.source(self.source)
            if before and (before.fingerprint, before.info) == (fingerprint, notes):
                same = [(entry.kind, entry.definition, entry.extra) for entry in before.entries]
                if same == [(entry.kind, entry.definition, entry.extra) for entry in entries]:
                    return
            registry.publish(self.source, entries, fingerprint=fingerprint, info=notes)
        self._check_choice()

    def restore(self) -> bool:
        """Offer what it did the last time, without opening it."""
        if self.fingerprint is None or not self._opens:
            return False

        def bind(info: dict[str, Any], entries: Iterable[Entry]) -> None:
            self.connector.notes = dict(info)
            for entry in entries:
                entry.target = _Target(self, entry.kind, entry.key)

        with self._publishing:
            self._collect()
            found = self.manager.registry.restore(self.source, self.fingerprint, bind=bind)
        if found:
            self.is_unknown = False
            self._check_choice()
        return found

    def _check_choice(self) -> None:
        """Mention tools that the settings name but that do not exist."""
        missing = self.missing()
        if missing:
            self.connector.log.warning("there is no tool %s", " or ".join(missing))

    def missing(self) -> list[str]:
        """The tools that the settings name but that do not exist, as far as is known."""
        wanted = [*(self.common.tools or ()), *(self.common.also or ())]
        if not wanted or self.is_unknown:
            return []
        have = {entry.key for entry in self.entries() if entry.kind == TOOL}
        return [each for each in wanted if each not in have and self._full_name(each) not in have]

    def left_out(self) -> list[str]:
        """The tools that it has, but that the settings do not name. Empty while it is closed."""
        have = {entry.key for entry in self.entries() if entry.kind == TOOL}
        names = [
            item.definition()["name"]
            for item in (*self._marked, *self.connector.added())
            if item.kind == TOOL
        ]
        return [name for name in names if self._full_name(name) not in have]

    def entries(self) -> list[Entry]:
        source = self.manager.registry.source(self.source)
        return list(source.entries) if source is not None else []

    def changed(self) -> None:
        """It has added or removed something. While it is being opened, that can wait."""
        with self._lock:
            self._must_publish = not self.is_open
            if self._must_publish:
                return
        self.publish()

    # -- being used --------------------------------------------------------

    def enter(self, cancel: CancelToken | None = None, *, is_patient: bool = False) -> None:
        """Open it if necessary, and keep it open until :meth:`leave`.

        Raises :class:`ToolError` if that does not work, or not soon enough for
        somebody who is not patient.
        """
        with self._lock:
            if self._is_unplugged:
                raise ToolError(f"{self.name} is not plugged in any more.")
            opening = self._begin()
            self._uses += 1
        if opening is None:
            return
        try:
            if not opening.wait(None if is_patient else self.connector.start_seconds, cancel):
                raise ToolError(f"{self.name} is still starting. Try again in a moment.")
            if opening.problem:
                raise ToolError(f"{self.name} cannot be used: {opening.problem}")
        except BaseException:
            self.leave()
            raise

    def leave(self) -> None:
        with self._lock:
            self._uses -= 1
            self._last_used = time.monotonic()

    def begin(self) -> None:
        """Open it if necessary, without waiting for that."""
        with self._lock:
            if not self._is_unplugged:
                self._begin()

    def _begin(self) -> _Opening | None:
        """Returns None if it is open already. Lock held."""
        if self.is_open and not self.connector.is_alive():
            self.is_open, self._must_close = False, True
        elif not self._opens and not self._must_close:
            self.is_open = True
        if self.is_open:
            return None
        if self._opening is None:
            self._opening = _Opening()
            threading.Thread(
                target=self._open, args=(self._opening,), name=f"open {self.name}", daemon=True
            ).start()
        return self._opening

    def _open(self, opening: _Opening) -> None:
        """Open it, in a thread of its own. So nobody has to wait who does not want to."""
        connector = self.connector
        if self.manager.is_running and connector._end.cancelled:
            connector._end = CancelToken()  # it was closed, but not for good
        problem = ""
        if self.predecessor is not None:
            self.predecessor.join(CLOSE_SECONDS)
            self.predecessor = None
        with self._turn:
            if self._must_close:
                self._close_quietly()
            connector._added = dict(self._first)
            try:
                if self._opens:
                    self.manager.finish(connector.open(), connector._end)
                    self.is_unknown = self._must_publish = False
                    self.publish()
            except BaseException as exc:
                problem = _explain(exc)
                self._close_quietly()
            while not self._settle(problem):
                try:
                    self.publish()
                except HallwayError as exc:
                    connector.log.warning("it offers something that cannot be used: %s", exc)
        if not (problem and connector._end.cancelled):  # then nobody wants to know
            self.report(problem)
        opening.finish(problem)
        self._tell()
        self.manager.look_after()

    def _settle(self, problem: str) -> bool:
        """From now on it is open, or it is not.

        Returns False if that has to wait, because another thread of it was faster, and it
        offers something new already.
        """
        with self._lock:
            if self._must_publish and not problem:
                self._must_publish = False
                return False
            self._must_close = False
            self._opening = None
            self.is_open = not problem
            self._told = set()
            self._last_used = self._opened = time.monotonic()
            return True

    def report(self, problem: str) -> None:
        """Remember what is wrong. An empty text says that it works again."""
        before, self.problem = self.problem, problem
        if problem:
            self.next_try = time.monotonic() + self._pause
            self._pause = min(self._pause * 2, MAX_RETRY_SECONDS)
            if problem != before:
                self.connector.log.warning("%s", problem)
        else:
            self._pause = RETRY_SECONDS
            if before:
                self.connector.log.info("it works again")

    def lost(self, problem: str) -> None:
        """The connection is broken. If somebody follows a resource, open it again."""
        with self._lock:
            if not self.is_open:
                return
            self.is_open, self._must_close = False, True
        self.connector.log.info("%s", problem)
        now = time.monotonic()
        if now - self._opened > _STEADY_SECONDS:
            self._short_pause = _PAUSE_SECONDS
        self.next_try = now + self._short_pause
        self._short_pause = min(self._short_pause * 2, MAX_RETRY_SECONDS)
        self.manager.look_after()

    def follow(self, uris: set[str]) -> None:
        """Clients have subscribed to these resources of it, and to no others."""
        if uris == self.followed:
            return
        self.followed = uris
        if self.is_open:
            self._tell()
        elif uris:
            self.begin()  # which tells it as well
        self.manager.look_after()

    def _tell(self) -> None:
        """Make sure that the connector knows what clients have subscribed to."""
        with self._telling:
            while self.follows and self.is_open and self._told != self.followed:
                wanted = set(self.followed)
                try:
                    self.manager.finish(self.connector.follow(set(wanted)), self.connector._end)
                except Exception as exc:
                    self.connector.log.warning("nobody hears about changes: %s", _explain(exc))
                new, self._told = wanted - self._told, wanted
                for uri in new:
                    # It may have changed after the client has subscribed, but before the
                    # connector has begun to look, or while there was no connection.
                    self.updated(uri)

    def _close_quietly(self) -> None:
        if not self._closes:
            return
        try:
            self.manager.finish(self.connector.close())
        except Exception as exc:
            self.connector.log.debug("closing it failed: %s", _explain(exc))

    # -- being closed ------------------------------------------------------

    def due(self) -> float | None:
        """When somebody has to have a look at it: whether it can be closed because
        nobody uses it, or opened again because somebody would like to know about
        changes. None if there is nothing to do."""
        if self.followed:
            return None if self.is_open or self._opening is not None else self.next_try
        idle = self.connector.idle_seconds
        if idle is None or not self.is_open:
            return None
        if self.manager.is_frugal:
            idle = min(idle, _FRUGAL_SECONDS)
        now = time.monotonic()
        with self._lock:
            is_used = self._uses > 0
        return now + idle if is_used or self.connector.is_needed() else self._last_used + idle

    def tend(self) -> None:
        """Do what :meth:`due` was about."""
        if self.followed:
            if not self.is_open and time.monotonic() >= self.next_try:
                self.begin()
            return
        with self._turn:
            due = self.due()
            with self._lock:
                if due is None or due > time.monotonic() or self._uses:
                    return
                self.is_open = False  # whoever comes now has to wait for the lock
            self._close_quietly()

    def renew(
        self, is_wanted: Callable[[], bool] | None = None, *, is_patient: bool = False
    ) -> None:
        """Open it again, to find out what it offers now. Raises :class:`ToolError`.

        ``is_wanted`` is asked if it is open. Somebody else may have been faster.
        """
        with self._lock:
            if self.is_open and (is_wanted is None or is_wanted()):
                self.is_open, self._must_close = False, True
        self.enter(is_patient=is_patient)
        self.leave()

    def end(self) -> None:
        """Stop watching and close it. It can be used again afterwards."""
        self.connector._end.cancel()
        self.followed = set()
        watcher = self._watcher
        if watcher is not None and watcher is not threading.current_thread():
            watcher.join(_NOTICE_SECONDS)
        with self._turn:
            with self._lock:
                was_open, self.is_open = self.is_open, False
            if was_open or self._must_close:
                self._must_close = False
                self._close_quietly()

    def unplug(self) -> None:
        with self._lock:
            self._is_unplugged = True
        with self._publishing:
            self.manager.registry.withdraw(self.source)

    # -- watching ----------------------------------------------------------

    @property
    def watches(self) -> bool:
        return self._watches

    def start_watching(self) -> None:
        connector = self.connector
        if connector._end.cancelled:
            connector._end = CancelToken()
        if self._watches and (self._watcher is None or not self._watcher.is_alive()):
            self._watcher = threading.Thread(
                target=self._watch, args=(connector._end,), name=self.name, daemon=True
            )
            self._watcher.start()

    def _watch(self, end: CancelToken) -> None:
        turn = self.manager.wait_for_turn(self.name)
        pause = _PAUSE_SECONDS
        try:
            while not end.cancelled:
                started = time.monotonic()
                try:
                    self.enter(is_patient=True)
                    try:
                        self.manager.finish(self.connector.watch(), end)
                        return  # it is done
                    finally:
                        self.leave()
                except BaseException as exc:
                    if end.wait(0):
                        return
                    if self.is_open:  # otherwise somebody has reported it already
                        self.report(_explain(exc))
                        with self._lock:
                            self.is_open, self._must_close = False, True
                if time.monotonic() - started > _STEADY_SECONDS:
                    pause = _PAUSE_SECONDS
                end.wait(pause)
                pause = min(pause * 2, MAX_RETRY_SECONDS)
        finally:
            if turn is not None:
                os.close(turn)

    # -- for the connector -------------------------------------------------

    def emit(self, event: str, data: dict[str, Any]) -> None:
        self.manager.events.log.emit(event, data, source=self.name)

    def updated(self, uri: str) -> None:
        self.manager.resources.updated(uri)

    # -- for people --------------------------------------------------------

    def status(self) -> dict[str, Any]:
        offers: dict[str, list[str]] = {}
        for entry in self.entries():
            offers.setdefault(KINDS[entry.kind].group, []).append(entry.key)
        if self.is_open:
            state = "open"
        elif self._opening is not None:
            state = "starting"
        elif self.problem:
            state = "failed"
        else:
            state = "new" if self.is_unknown else "ready"
        found: dict[str, Any] = {"kind": self.kind, "state": state, "offers": offers}
        if self.problem:
            found["problem"] = self.problem
        if self.watches:
            found["sends"] = [f"{self.name}.{event}" for event in self.connector.sends]
        facts = self.connector.facts() if self.is_open else {}
        return {**found, "facts": facts} if facts else found


class Connectors:
    """The part of a server that other things are plugged into."""

    name = "connectors"

    def __init__(
        self,
        registry: Registry,
        events: EventBus,
        resources: Resources,
        *,
        kinds_folder: str = "",
        data: str = "",
    ) -> None:
        """``kinds_folder`` contains the user's own kinds, and ``data`` what connectors keep."""
        self.registry = registry
        self.events = events
        self.resources = resources
        self.kinds_folder = kinds_folder
        self._data = data
        #: Only does what somebody asks for, and does not watch anything. That is
        #: right for a program that ends after one command.
        self.is_passive = False
        #: Whether to open at the start what was never open, to learn what it offers.
        self.is_curious = True
        #: Called with the name of a connector that everybody has to wait for.
        self.on_wait: Callable[[str], object] | None = None
        self.is_frugal = False
        self.server: Server | None = None
        self._plugs: dict[str, Plug] = {}
        #: From the settings: what is switched off, and what cannot be used.
        self._off: dict[str, str] = {}
        self._problems: dict[str, str] = {}
        self._lock = threading.RLock()
        self._is_running = False
        self._opener: threading.Thread | None = None
        #: Tells connectors what clients have subscribed to, and whether it has to
        #: do that once more.
        self._sharer: threading.Thread | None = None
        self._must_share = False
        self._timer_lock = threading.Lock()
        self._timer: Any = None
        self._uses_reactor = False
        self._forget_power: Callable[[], None] | None = None
        registry.add_folder(_Place(self))

    def finish(self, value: Any, cancel: CancelToken | None = None) -> Any:
        """What a method returned. If it was ``async``, wait until it has done its work."""
        if self.server is None:
            return finish(value)
        return self.server.coroutines.finish(value, cancel)

    # -- for applications --------------------------------------------------

    def plug(
        self,
        name: str,
        what: Connector | type[Connector] | dict[str, Any] | str,
        /,
        **settings: Any,
    ) -> Connector:
        """Plug something in, which also works while the server is running.

        ``what`` is a :class:`Connector`, or the settings of one as they are in
        ``config.json``::

            app.connectors.plug("lamp", Lamp(address="192.168.1.5"))
            app.connectors.plug("notes", {"command": ["python", "notes_server.py"]})
            app.connectors.plug("phone", "phone", tools=["phone_notify"])

        ``settings`` are more of them. For a Connector that exists already, these are
        only the ones that every connector has, such as ``prefix``. Raises
        :class:`ConfigError` if something is wrong with them.
        """
        self._check_name(name)
        if isinstance(what, Connector):
            common, others = kinds.split(settings)
            if others:
                raise ConfigError(f"{name}: {next(iter(others))} belongs to the connector itself")
            plug = Plug(self, name, what, common, kind=type(what).__name__)
        elif isinstance(what, type):
            common, own = kinds.split(settings)
            plug = Plug(self, name, _made(name, what, own), common, kind=what.__name__)
        else:
            given = {**(what if isinstance(what, dict) else {"use": what}), **settings}
            try:
                plug = self._build(name, given, filled_in(given), is_strict=True)
            except ConfigError as exc:
                raise ConfigError(f"{name}: {exc}") from None
        with self._lock:
            if name in self._plugs:
                raise ConfigError(f"{name} is plugged in already")
            self._insert(plug)
        return plug.connector

    def unplug(self, name: str) -> bool:
        """Withdraw everything that a connector offers, and close it. False if there is none."""
        plug = self._plugs.get(name)
        if plug is None:
            return False
        self._end([(plug, self._withdraw(plug))])
        return True

    def _withdraw(self, plug: Plug) -> threading.Thread:
        """Nobody can use it from now on. The thread that is returned closes it."""
        with self._lock:
            if self._plugs.get(plug.name) is plug:
                del self._plugs[plug.name]
        plug.unplug()
        return _ending(plug)

    def _end(self, ending: list[tuple[Plug, threading.Thread]]) -> None:
        """Wait until they are closed, but not forever."""
        limit = time.monotonic() + CLOSE_SECONDS
        for plug, thread in ending:
            thread.join(max(0.0, limit - time.monotonic()))
            if thread.is_alive():
                plug.connector.log.warning("it does not close")
        self.look_after()

    def get(self, name: str) -> Connector | None:
        plug = self._plugs.get(name)
        return plug.connector if plug is not None else None

    def plugs(self) -> list[Plug]:
        with self._lock:
            return list(self._plugs.values())

    @property
    def is_running(self) -> bool:
        return self._is_running

    def status(self) -> dict[str, dict[str, Any]]:
        """What is plugged in, and how it is doing.

        Its ``state`` is ``open``, ``starting``, ``ready`` for the next use, ``new`` if
        nobody has tried it yet, ``failed`` or ``off``. Only those that wait for
        something by themselves have an entry ``sends``.
        """
        found = {plug.name: plug.status() for plug in self.plugs()}
        found.update({name: {"kind": kind, "state": "off"} for name, kind in self._off.items()})
        for name, problem in self._problems.items():
            found[name] = {"kind": "", "state": "failed", "problem": problem}
        return dict(sorted(found.items()))

    def problems(self) -> dict[str, str]:
        """What does not work right now, and why."""
        found = {name: each["problem"] for name, each in self.status().items() if "problem" in each}
        return _labelled(found)

    def refresh(self, name: str, *, is_patient: bool = False) -> None:
        """Open it, to find out what it offers now. Raises :class:`HallwayError`.

        Who ``is_patient`` waits even if it takes minutes, because a program has to
        be downloaded first.
        """
        plug = self._plugs.get(name)
        if plug is None:
            raise ConfigError(self._problems.get(name) or f"{name} is not plugged in")
        plug.renew(is_patient=is_patient)

    # -- for the settings ---------------------------------------------------

    def follow(self, wanted: dict[str, dict[str, Any]]) -> dict[str, str]:
        """Plug in what the settings say, and unplug what they do not say any more.

        Returns what cannot be used, and why, like :meth:`problems`. What has not
        changed is left alone.
        """
        problems: dict[str, str] = {}
        off = {}
        given = {}
        for name, settings in wanted.items():
            try:
                self._check_name(name)
                if settings.get("disabled"):
                    off[name] = kinds.kind_of(name, settings, self.kinds_folder)
                else:
                    given[name] = settings, filled_in(settings)
            except HallwayError as exc:
                problems[name] = str(exc)
        with self._lock:
            ending = {
                plug.name: self._withdraw(plug)
                for plug in self.plugs()
                if plug.is_from_home and plug.settings != given.get(plug.name)
            }
            for name, both in given.items():
                known = self._plugs.get(name)
                try:
                    if known is None:
                        plug = self._build(name, *both)
                        plug.is_from_home = True
                        plug.predecessor = ending.get(name)
                        self._insert(plug)
                    elif not known.is_from_home:
                        raise ConfigError("the application has something else with this name")
                except (HallwayError, OSError) as exc:
                    problems[name] = str(exc)
        self._off, self._problems = off, problems
        return _labelled(problems)

    def _build(
        self,
        name: str,
        settings: dict[str, Any],
        expanded: dict[str, Any],
        *,
        is_strict: bool = False,
    ) -> Plug:
        """Make a connector from its settings. Raises :class:`ConfigError`.

        ``is_strict`` refuses settings that do not exist. Otherwise they are ignored,
        because other programs may have more of them for the same thing.
        """
        kind = kinds.kind_of(name, settings, self.kinds_folder)
        cls, file = kinds.find(kind, self.kinds_folder)
        common, own = kinds.split(expanded)
        if not is_strict:
            accepted = settings_of(cls).schema.get("properties", {})
            for each in [each for each in own if each not in accepted]:
                _log.info("%s: %s", name, unknown_setting(cls, each))
                del own[each]
        return Plug(
            self,
            name,
            cls(**own),
            common,
            kind=kind,
            settings=(settings, expanded),
            fingerprint=_fingerprint(kind, settings, file),
            file=file,
        )

    def _check_name(self, name: str) -> None:
        if not NAME.fullmatch(name):
            raise ConfigError(f"{name!r} cannot be the name of a connector. Such as: my-lamp")

    # -- as a part of a server ----------------------------------------------

    def install(self, server: Server) -> None:
        self.server = server
        self._forget_power = server.observe(self._server_event)
        self.resources.unlisted = self._unlisted
        server.hub.on_interest(self._interest_changed)
        self.registry.on_change(self._registry_changed)

    def capabilities(self, era: str) -> dict[str, Any]:
        return {}

    def start(self) -> None:
        with self._lock:
            self._is_running = True
            for plug in self._plugs.values():
                try:
                    self._show(plug)
                except HallwayError as exc:
                    plug.report(str(exc))
        self._begin()

    def stop(self) -> None:
        with self._lock:
            self._is_running = False
            plugs = list(self._plugs.values())
        # All of them at the same time, because a program may need a moment to end.
        self._end([(plug, _ending(plug)) for plug in plugs])

    def _insert(self, plug: Plug) -> None:
        """Lock held."""
        self._plugs[plug.name] = plug
        if self._is_running:
            try:
                self._show(plug)
            except BaseException:
                del self._plugs[plug.name]
                plug.unplug()
                raise
            self._begin()
        else:
            plug._collect()  # reports mistakes where they are made

    def _show(self, plug: Plug) -> None:
        if not plug.restore():
            plug.publish()

    def _begin(self) -> None:
        """Watch, and open what has to be opened first."""
        if self.is_passive:
            for plug in self._waiting():
                if self.on_wait is not None:
                    self.on_wait(plug.name)
                _try(plug)
            return
        for plug in self.plugs():
            plug.start_watching()
        self._open_waiting()

    def _waiting(self) -> list[Plug]:
        """Those of which nobody knows yet what they offer."""
        now = time.monotonic()
        if not self.is_curious:
            return []
        return [
            plug
            for plug in self.plugs()
            if plug.is_unknown and not plug.is_open and now >= plug.next_try
        ]

    def _open_waiting(self) -> None:
        """Open them one after the other, so that a phone does not have to do all at once."""
        with self._lock:
            if self._opener is not None or not self._is_running:
                return
            waiting = [plug for plug in self._waiting() if not plug.watches]
            if not waiting:
                return
            self._opener = threading.Thread(
                target=self._open_all, args=(waiting,), name="connectors", daemon=True
            )
            self._opener.start()

    def _open_all(self, plugs: list[Plug]) -> None:
        for plug in plugs:
            if self._is_running:
                _try(plug)
        with self._lock:
            self._opener = None

    # -- resources that clients follow ---------------------------------------

    def _unlisted(self, uri: str) -> Entry | None:
        """Whether one of the connectors knows an address that is in no list."""
        for plug in self.plugs():
            entry = plug.unlisted(uri)
            if entry is not None:
                return entry
        return None

    def _registry_changed(self, lists: set[str]) -> None:
        """Other resources may belong to the same addresses now."""
        if RESOURCES in lists:
            self._interest_changed()

    def _interest_changed(self) -> None:
        """A client has started or stopped listening to resources. Must be quick."""
        server = self.server
        if server is None or not any(plug.follows for plug in self.plugs()):
            return
        if server.hub.watched_uris() or any(plug.followed for plug in self.plugs()):
            with self._lock:
                self._must_share = True
                if self._sharer is None and self._is_running:
                    # One after the other, so that the last change also comes last.
                    self._sharer = threading.Thread(
                        target=self._share_all, name="connectors", daemon=True
                    )
                    self._sharer.start()

    def _share_all(self) -> None:
        while True:
            with self._lock:
                if not self._must_share or not self._is_running:
                    self._sharer = None
                    return
                self._must_share = False
            self._share_interest()

    def _share_interest(self) -> None:
        server = self.server
        if server is None or not self._is_running:
            return
        wanted: dict[str, set[str]] = {}
        for uri in server.hub.watched_uris():
            try:
                source = self.resources.find(uri)[0].source
            except NotFound:
                continue
            wanted.setdefault(source, set()).add(uri)
        for plug in self.plugs():
            if plug.follows:
                plug.follow(wanted.get(plug.source, set()))

    # -- as a folder of the registry ----------------------------------------

    def look(self) -> None:
        """Notice changed files, and try again what did not work."""
        if not self._plugs or not self._is_running:
            return
        for plug in self.plugs():
            if plug.file and _stamp(plug.file) != plug.file_stamp:
                self._reload(plug)
        if not self.is_passive and self._opener is None and self._waiting():
            self._open_waiting()

    def _reload(self, plug: Plug) -> None:
        plug.file_stamp = _stamp(plug.file)
        assert plug.settings is not None
        try:
            new = self._build(plug.name, *plug.settings)
        except HallwayError as exc:
            plug.report(str(exc))  # the last version that worked goes on
            return
        new.is_from_home = plug.is_from_home
        with self._lock:
            if self._plugs.get(plug.name) is not plug:
                return
            new.predecessor = self._withdraw(plug)
            self._insert(new)
        _log.info("%s has changed", plug.name)

    # -- closing what nobody uses, and opening what has to be open ------------

    def _server_event(self, event: str, data: dict[str, Any]) -> None:
        if event == "power":
            self.is_frugal = bool(data.get("tight"))
            server = self.server
            if self.is_frugal and server is not None and self._uses_reactor:
                server.reactor.call(self._schedule)

    def look_after(self) -> None:
        """Have the server's I/O thread run a timer while there is something to do."""
        server = self.server
        if server is None or self.is_passive:
            return
        with self._timer_lock:
            wanted = self._is_running and any(plug.due() is not None for plug in self.plugs())
            if wanted:
                if not self._uses_reactor:
                    self._uses_reactor = True
                    server.reactor.acquire()
                server.reactor.call(self._schedule)
            elif self._uses_reactor:
                self._uses_reactor = False
                server.reactor.release()

    def _schedule(self) -> None:
        """Come back when there is something to do. On the I/O thread."""
        timer, self._timer = self._timer, None
        if timer is not None:
            timer.cancel()
        server = self.server
        if server is None or not self._uses_reactor:
            return
        due = [each for each in (plug.due() for plug in self.plugs()) if each is not None]
        if due:
            pause = max(min(due) - time.monotonic(), 0.05)
            self._timer = server.reactor.later(pause, self._tidy)

    def _tidy(self) -> None:
        self._timer = None
        server = self.server
        # Closing may take a moment, and all sockets would have to wait.
        if server is None or not server.pool.submit(self._tend):
            self._schedule()

    def _tend(self) -> None:
        for plug in self.plugs():
            plug.tend()
        self.look_after()

    # -- files ---------------------------------------------------------------

    def folder_of(self, name: str) -> str:
        return os.path.join(self._data, name) if self._data else ""

    def wait_for_turn(self, name: str) -> int | None:
        """Wait until no other server of this home watches the same connector.

        That costs nothing: the thread sleeps until the other server ends. Returns
        what has to be closed in the end.
        """
        if not self._data:
            return None
        try:
            import fcntl

            os.makedirs(self._data, mode=0o700, exist_ok=True)
            path = os.path.join(self._data, f"{name}.lock")
            fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
        except (ImportError, OSError):
            return None
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
        except OSError:
            os.close(fd)
            return None
        return fd


class _Place:
    """What the registry looks at before every use."""

    def __init__(self, connectors: Connectors) -> None:
        self._connectors = connectors

    def start(self, registry: Registry) -> None:
        pass  # the connectors are a part of the server as well

    def stop(self) -> None:
        pass

    def forget(self) -> None:
        for plug in self._connectors.plugs():
            plug.next_try = 0.0

    def directories(self) -> list[str]:
        folder = self._connectors.kinds_folder
        return [folder] if any(plug.file for plug in self._connectors.plugs()) else []

    def check(self, registry: Registry, *, force: bool = False) -> None:
        self._connectors.look()


def _try(plug: Plug) -> None:
    """Open it to see what it offers. If that fails, the plug remembers why."""
    try:
        plug.enter()
    except ToolError:
        return
    plug.leave()


def _ending(plug: Plug) -> threading.Thread:
    """Closing may take a moment, so it has a thread of its own."""
    thread = threading.Thread(target=plug.end, name=f"close {plug.name}", daemon=True)
    thread.start()
    return thread


def _labelled(problems: dict[str, str]) -> dict[str, str]:
    return {f"connectors.{name}": f"{name}: {problem}" for name, problem in problems.items()}


def _made(name: str, cls: type[Connector], settings: dict[str, Any]) -> Connector:
    try:
        return cls(**settings)
    except HallwayError as exc:
        raise ConfigError(f"{name}: {exc}") from exc


def filled_in(settings: dict[str, Any]) -> dict[str, Any]:
    """Put the variables into all texts, also inside lists and objects.

    In the command of a program, ``$1`` and ``$HOME`` are a matter of the program.
    Besides, all others could see a password among its arguments.
    """
    from ..config import fill_in

    def fill(value: Any) -> Any:
        if isinstance(value, str):
            return fill_in(value)
        if isinstance(value, dict):
            return {key: fill(each) for key, each in value.items()}
        return [fill(each) for each in value] if isinstance(value, list) else value

    return {name: each if name == "run" else fill(each) for name, each in settings.items()}


def _fingerprint(kind: str, settings: dict[str, Any], file: str) -> str:
    """Changes with everything that could change what a connector offers.

    It ends up in a file, so it must not contain a password.
    """
    from binascii import crc32
    from zlib import adler32

    from .. import __version__

    text = json.dumps([__version__, kind, settings, _stamp(file)], sort_keys=True).encode()
    return f"{len(text):x}-{crc32(text):x}-{adler32(text):x}"


def _stamp(path: str) -> tuple[int, int] | None:
    if not path:
        return None
    try:
        found = os.stat(path)
    except OSError:
        return None
    return found.st_mtime_ns, found.st_size


def full_name(connector: str, name: str, prefix: str | None = None) -> str:
    """How a tool of a connector is called: ``switch`` of ``lamp`` becomes ``lamp_switch``."""
    if prefix is None:
        own = connector.replace("-", "_")
        usual = name.replace("-", "_").lower()
        # A tool called "lamp" is not "lamp_lamp".
        if usual == own.lower() or usual.startswith(f"{own.lower()}_"):
            return name
        prefix = f"{own}_"
    return prefix + name


def full_address(connector: str, uri: str) -> str:
    """The address of a resource: ``state`` of ``lamp`` becomes ``lamp://state``."""
    from ..protocol.uri import has_scheme

    if has_scheme(uri):
        return uri
    scheme = connector.replace("_", "-").lower()
    return f"{scheme if scheme[0].isalpha() else f'x-{scheme}'}://{uri}"


def _complete_address(item: Any, name: str) -> None:
    """Change the address of a resource, if it is not complete."""
    address = full_address(name, item.uri)
    if address != item.uri:
        item.uri = address


def _explain(exc: BaseException) -> str:
    from ..kit.failure import explain, trace

    if isinstance(exc, HallwayError):
        return str(exc)
    if isinstance(exc, OSError) and exc.strerror:
        return f"{exc.strerror}: {exc.filename}" if exc.filename else exc.strerror
    _log.debug("%s", trace(exc))
    return explain(exc)
