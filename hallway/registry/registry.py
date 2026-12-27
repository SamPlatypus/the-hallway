"""The registry: every tool, resource and prompt that a server offers.

Definitions come from *sources*: a plugin file, the application that embeds
the server, or another server. A source is always replaced as a whole, so
clients never see half of an update. What clients may see is a merged, sorted
and immutable catalog, which can be read without locking.
"""

from __future__ import annotations

import os
import threading
import time

from .. import log
from ..errors import LifecycleError, RpcError
from ..protocol import jsonrpc
from . import definitions
from .definitions import CHANGING, KINDS, DefinitionError
from .store import Store

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable, Iterable
    from typing import Any, Protocol, TypeVar

    from ..server.core import Server
    from .schema import Schema
    from .store import Record
    from .watch import Watcher

    class Place(Protocol):
        """Where definitions come from, such as a :class:`Folder`."""

        def start(self, registry: Registry) -> None: ...
        def stop(self) -> None: ...
        def forget(self) -> None: ...
        def check(self, registry: Registry, *, force: bool = False) -> None: ...
        def directories(self) -> list[str]: ...

    AnyPlace = TypeVar("AnyPlace", bound=Place)

_log = log.get("registry")

#: Before the names of what the user has switched off. The value is true, or the
#: time since when it is on again.
_DISABLED = "disabled/"
#: When to try again if the server is too busy to look at a changed file.
_RETRY_SECONDS = 1.0
#: How long to wait for another thread that is looking for changes. Usually it
#: takes less than a thousandth of a second, but it may be loading a plugin.
_PATIENCE_SECONDS = 0.1


class Entry:
    """One definition with everything the registry knows about it."""

    __slots__ = (
        "_schemas",
        "changed_at",
        "definition",
        "extra",
        "key",
        "kind",
        "revision",
        "source",
        "target",
        "version",
    )

    def __init__(
        self,
        kind: str,
        definition: dict[str, Any],
        *,
        extra: dict[str, Any] | None = None,
        target: Any = None,
    ) -> None:
        self.kind = kind
        self.definition = definition
        #: Private facts that are stored along with the definition but never
        #: sent to a client, such as a time limit. Must be JSON.
        self.extra = extra or {}
        #: What carries out the work. Not stored.
        self.target = target
        #: Identifies it among the definitions of its kind.
        self.key: str = str(definition.get(KINDS[kind].key, "")) if kind in KINDS else ""
        self.source: str = ""
        self.revision = 0
        self.version = ""
        self.changed_at = 0.0
        self._schemas: dict[str, Schema] = {}

    def schema(self, field: str) -> Schema:
        """The compiled schema in a field such as ``inputSchema``.

        It may also be one of the private facts, such as ``arguments``.
        """
        if field not in self._schemas:
            from .schema import Schema

            # The definition of a prompt has "arguments" as well, but no schema.
            known = self.extra if field in self.extra else self.definition
            self._schemas[field] = Schema(known[field])
        return self._schemas[field]

    @property
    def is_harmless(self) -> bool:
        """Whether using it changes nothing. Tools have to say so themselves."""
        hints = self.definition.get("annotations") or {}
        return self.kind not in CHANGING or hints.get("readOnlyHint") is True

    def _adopt(self, record: Record) -> None:
        self.key = record.key
        self.revision = record.revision
        self.version = record.version
        self.changed_at = record.changed_at

    def __repr__(self) -> str:
        return f"<{self.kind} {self.key!r} {self.version} from {self.source}>"


class Source:
    """Where definitions come from."""

    __slots__ = ("entries", "error", "fingerprint", "id", "info", "priority")

    def __init__(
        self,
        id: str,
        entries: tuple[Entry, ...],
        fingerprint: str | None,
        info: dict[str, Any],
        priority: int,
    ) -> None:
        self.id = id
        self.entries = entries
        #: Identifies the exact content that the entries were loaded from.
        self.fingerprint = fingerprint
        self.info = info
        self.priority = priority
        #: Why the latest version could not be loaded. The entries are then
        #: those of the version before.
        self.error: str | None = None


class Registry:
    """Collects definitions and serves them. Safe to use from any thread.

    ``path`` is the SQLite file that remembers them. Without one, everything
    is forgotten in the end.
    """

    def __init__(self, path: str | None = None) -> None:
        self.store = Store(path)
        self._lock = threading.RLock()
        self._refreshing = threading.Lock()
        self._refreshing_thread: int | None = None
        self._refresh_again = False
        self._sources: dict[str, Source] = {}
        self._disabled: frozenset[str] = frozenset()
        self._enabled: dict[str, float] = {}
        self._catalog: dict[str, dict[str, Entry]] = {kind: {} for kind in KINDS}
        self._hidden: list[Entry] = []
        self._observers: list[Callable[[set[str]], object]] = []
        self._folders: list[Any] = []
        self._is_open = False
        self._server: Server | None = None
        self._instance = os.urandom(8).hex()
        self._watcher: Watcher | None = None
        self._watch_lock = threading.Lock()

    # -- opening and closing ---------------------------------------------

    def open(self) -> None:
        """Open the file. Happens by itself on first use."""
        with self._lock:
            if not self._is_open:
                self.store.open()
                self._is_open = True
                self._read_switches()

    def close(self) -> None:
        """Close the file. What was published stays, and it can be reopened."""
        with self._lock:
            self._is_open = False
            self.store.close()

    def on_change(self, callback: Callable[[set[str]], object]) -> Callable[[], None]:
        """Call back with the changed lists: ``tools``, ``prompts``, ``resources``.

        Returns a function that removes the callback.
        """
        self._observers.append(callback)

        def remove() -> None:
            if callback in self._observers:
                self._observers.remove(callback)

        return remove

    # -- publishing ------------------------------------------------------

    def publish(
        self,
        source: str,
        entries: Iterable[Entry],
        *,
        fingerprint: str | None = None,
        info: dict[str, Any] | None = None,
        priority: int = 0,
    ) -> None:
        """Replace everything that ``source`` offers.

        If two sources define the same name, the one with the lower priority
        number wins, then the one whose id sorts first. Raises
        :class:`DefinitionError` if anything is wrong, and changes nothing then.
        """
        checked: dict[tuple[str, str], Entry] = {}
        for entry in entries:
            entry.definition = definitions.check(entry.kind, entry.definition)
            entry.key = entry.definition[KINDS[entry.kind].key]
            entry.source = source
            if (entry.kind, entry.key) in checked:
                raise DefinitionError(f"{entry.kind} {entry.key!r} is defined twice")
            checked[entry.kind, entry.key] = entry
        info = info or {}
        with self._lock:
            self.open()
            records = self.store.save(
                source,
                fingerprint,
                info,
                [(e.kind, e.key, e.definition, e.extra) for e in checked.values()],
            )
            for record in records:
                checked[record.kind, record.key]._adopt(record)
            self._sources[source] = Source(
                source, tuple(checked.values()), fingerprint, info, priority
            )
            changed = self._rebuild()
        self._announce(changed)

    def restore(
        self,
        source: str,
        fingerprint: str,
        *,
        priority: int = 0,
        bind: Callable[[dict[str, Any], list[Entry]], object] | None = None,
    ) -> bool:
        """Publish what is stored for ``source``, if it is still up to date.

        ``bind(info, entries)`` can set the ``target`` of the entries, which is
        not stored, before anybody sees them.
        """
        with self._lock:
            self.open()
            stored = self.store.load(source, fingerprint)
            if stored is None:
                return False
            info, records = stored
            entries = []
            for record in records:
                entry = Entry(record.kind, record.definition, extra=record.extra)
                entry.source = source
                entry._adopt(record)
                entries.append(entry)
            if bind is not None:
                bind(info, entries)
            self._sources[source] = Source(source, tuple(entries), fingerprint, info, priority)
            changed = self._rebuild()
        self._announce(changed)
        return True

    def report_failure(self, source: str, error: str, *, priority: int = 0) -> None:
        """Note that a source could not be loaded. Keeps its last good version."""
        _log.warning("cannot load %s: %s", source, error)
        with self._lock:
            known = self._sources.get(source)
            if known is None:
                known = self._sources[source] = Source(source, (), None, {}, priority)
            known.error = error

    def withdraw(self, source: str) -> None:
        """Remove a source with everything it offers."""
        with self._lock:
            self.open()
            if self._sources.pop(source, None) is None:
                return
            self.store.forget(source)
            changed = self._rebuild()
        self._announce(changed)

    def _rebuild(self) -> set[str]:
        """Merge all sources. Returns the lists that look different now."""
        catalog: dict[str, dict[str, Entry]] = {kind: {} for kind in KINDS}
        hidden = []
        for source in sorted(self._sources.values(), key=lambda s: (s.priority, s.id)):
            for entry in source.entries:
                winner = catalog[entry.kind].setdefault(entry.key, entry)
                if winner is not entry:
                    hidden.append(entry)
                    if entry not in self._hidden:
                        _log.warning(
                            "%s %r from %s is hidden by the one from %s",
                            *(entry.kind, entry.key, entry.source, winner.source),
                        )
        changed = set()
        for kind, entries in catalog.items():
            catalog[kind] = {
                key: entries[key]
                for key in sorted(entries)
                if f"{kind}/{key}" not in self._disabled
            }
            before = [entry.definition for entry in self._catalog[kind].values()]
            if before != [entry.definition for entry in catalog[kind].values()]:
                changed.add(KINDS[kind].group)
        self._catalog, self._hidden = catalog, hidden
        return changed

    def _announce(self, changed: set[str]) -> None:
        if changed:
            for observer in list(self._observers):
                try:
                    observer(changed)
                except Exception:
                    _log.exception("an observer failed")

    # -- discovery -------------------------------------------------------

    def add_folder(self, folder: AnyPlace) -> AnyPlace:
        """Publish what the files in a directory define, and keep up with changes."""
        self._folders.append(folder)
        return folder

    @property
    def folders(self) -> tuple[Any, ...]:
        return tuple(self._folders)

    def refresh(self, *, force: bool = False) -> None:
        """Notice what has changed on disk or by another process.

        Called before every use, so it has to be quick when nothing changed. If
        another thread is at it already, this only waits a moment for it. Then
        the current state is used, so that a slow plugin cannot block the others.

        ``force`` makes sure that changes up to now are found, now or by the
        thread that is at it.
        """
        self._refresh_again = self._refresh_again or force
        this_thread = threading.get_ident()
        if self._refreshing_thread == this_thread:
            return  # what is being looked at makes use of the registry itself
        patience = _PATIENCE_SECONDS
        while self._refreshing.acquire(timeout=patience):
            patience = 0.0
            self._refreshing_thread = this_thread
            try:
                force, self._refresh_again = self._refresh_again, False
                if self._is_open and self.store.changed_elsewhere():
                    self._reload_settings()
                for folder in self._folders:
                    folder.check(self, force=force)
            finally:
                self._refreshing_thread = None
                self._refreshing.release()
            if not self._refresh_again:
                break

    # -- reading ---------------------------------------------------------

    def get(self, kind: str, key: str) -> Entry | None:
        return self._catalog[kind].get(key)

    def entries(self, kind: str) -> list[Entry]:
        """Everything of one kind that is enabled, in a stable order."""
        return list(self._catalog[kind].values())

    def page(
        self, kind: str, cursor: Any = None, size: int = 100
    ) -> tuple[list[Entry], str | None]:
        """A part of :meth:`entries`, and the cursor for the next one.

        The cursor stands for the last key of the page. So nothing is skipped
        or repeated if the list changes while a client is going through it.
        """
        catalog = self._catalog[kind]
        keys = list(catalog)
        start = 0
        if cursor is not None:
            from bisect import bisect_right

            label, position = open_cursor(cursor)
            if label != kind:
                raise bad_cursor()
            start = bisect_right(keys, position)
        chosen = keys[start : start + size]
        following = make_cursor(kind, chosen[-1]) if start + size < len(keys) else None
        return [catalog[key] for key in chosen], following

    def sources(self) -> list[Source]:
        with self._lock:
            return sorted(self._sources.values(), key=lambda source: source.id)

    def source(self, id: str) -> Source | None:
        return self._sources.get(id)

    def history(self, kind: str, key: str) -> list[Record]:
        """The stored versions of a definition, the latest first."""
        entry = self.get(kind, key)
        return [] if entry is None else self.store.history(entry.source, kind, key)

    def status(self) -> dict[str, Any]:
        """A snapshot for monitoring."""
        with self._lock:
            return {
                "file": self.store.path if self.store.persistent else None,
                **{f"{kind}s": len(entries) for kind, entries in self._catalog.items()},
                "disabled": sorted(self._disabled),
                "hidden": [
                    f"{entry.kind}/{entry.key} from {entry.source}" for entry in self._hidden
                ],
                "errors": {s.id: s.error for s in self._sources.values() if s.error is not None},
            }

    # -- as a part of a server --------------------------------------------

    name = "registry"

    @property
    def server(self) -> Server | None:
        """The server that this registry is mounted on."""
        return self._server

    def install(self, server: Server) -> None:
        """Called by :meth:`Server.mount`."""
        if self._server is not None:
            raise LifecycleError("this registry belongs to another server already")
        self._server = server
        self.on_change(lambda groups: [server.hub.list_changed(group) for group in sorted(groups)])
        server.hub.on_interest(self._interest_changed)
        server.observe(self._server_event)

    def capabilities(self, era: str) -> dict[str, Any]:
        return {}

    def start(self) -> None:
        self.open()
        for folder in self._folders:
            folder.forget()
            folder.start(self)
        self.refresh(force=True)
        self._interest_changed()

    def stop(self) -> None:
        for folder in self._folders:
            folder.stop()
        with self._lock:
            if self._is_open and self._instance in self.store.servers():
                self.store.set_server(self._instance, None)
            self.close()
        self._interest_changed()

    def _server_event(self, event: str, data: dict[str, Any]) -> None:
        server = self._server
        if event != "state" or data["state"] != "running" or server is None:
            return
        if server.transports:  # otherwise it only serves the program it is part of
            from .servers import announce

            with self._lock:
                if self._is_open:
                    announce(self.store, self._instance, server)

    def _interest_changed(self) -> None:
        """Watch the folders only while there is a client to tell."""
        server = self._server
        if server is None or not self._folders:
            return
        unneeded = None
        with self._watch_lock:
            wanted = self._is_open and any(server.hub.wanted(kind.group) for kind in KINDS.values())
            if not wanted:
                unneeded, self._watcher = self._watcher, None
            elif self._watcher is None:
                from .watch import Watcher

                self._watcher = Watcher(server.reactor, self._folder_event)
                self._watcher.start(self._watched_directories)
        if unneeded is not None:
            unneeded.stop()

    def _watched_directories(self) -> list[str]:
        return [directory for folder in self._folders for directory in folder.directories()]

    def _folder_event(self) -> None:
        # Loading a plugin takes time, and this is the thread for all sockets.
        server = self._server
        if server is not None and not server.pool.submit(lambda: self.refresh(force=True)):
            server.reactor.later(_RETRY_SECONDS, self._folder_event)

    # -- choices of the user ---------------------------------------------

    def set_enabled(self, kind: str, key: str, enabled: bool) -> None:
        """Show or hide a definition. Remembered, also if its source vanishes."""
        if kind not in KINDS:
            raise ValueError(f"unknown kind {kind!r}")
        self.open()
        name = f"{kind}/{key}"
        was_enabled = self.store.settings(_DISABLED).get(name) is not True
        if enabled != was_enabled:
            self.store.set_setting(_DISABLED + name, time.time() if enabled else True)
        self._reload_settings()

    def is_enabled(self, kind: str, key: str) -> bool:
        return f"{kind}/{key}" not in self._disabled

    def switched_off(self, kind: str) -> list[str]:
        """The names of all definitions of one kind that the user has switched off."""
        return [name[len(kind) + 1 :] for name in self._disabled if name.startswith(f"{kind}/")]

    def enabled_since(self, kind: str, key: str) -> float:
        """When it was switched on again. 0 if it was never off."""
        return self._enabled.get(f"{kind}/{key}", 0.0)

    def _reload_settings(self) -> None:
        with self._lock:
            self._read_switches()
            changed = self._rebuild()
        self._announce(changed)

    def _read_switches(self) -> None:
        switches = self.store.settings(_DISABLED)
        self._disabled = frozenset(name for name, value in switches.items() if value is True)
        self._enabled = {name: value for name, value in switches.items() if value is not True}


def make_cursor(label: str, position: str) -> str:
    """Where to continue, in a form that clients pass back as it is."""
    from base64 import urlsafe_b64encode

    return urlsafe_b64encode(f"{label} {position}".encode()).decode().rstrip("=")


def open_cursor(cursor: Any) -> tuple[str, str]:
    """The label and the position in a cursor that a client sent."""
    from base64 import urlsafe_b64decode

    try:
        text = urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode()
    except (TypeError, ValueError):
        raise bad_cursor() from None
    label, separator, position = text.partition(" ")
    if not separator:
        raise bad_cursor()
    return label, position


def bad_cursor() -> RpcError:
    return RpcError(jsonrpc.INVALID_PARAMS, "Invalid params: unknown cursor")
