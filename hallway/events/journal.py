"""The file that remembers what has happened.

Every program of the same home writes and reads it: servers, scripts and the
``hallway`` command. Whoever was not running finds out later. Programs that are
waiting are told by the system (see :mod:`hallway.registry.watch`), so waiting
costs nothing.
"""

from __future__ import annotations

import json
import os
import threading
import time

from ..storage import Storage
from .event import Event, check_name, check_pattern, to_text

TYPE_CHECKING = False
if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Callable, Iterable, Iterator
    from typing import Any

    from ..registry.watch import Watcher
    from ..transport.reactor import Reactor

KEPT_EVENTS = 1000
#: How often old events are removed: after so many new ones.
_TIDY_EVERY = 50
#: How many events are read at once.
_BATCH = 100

_TABLES = """
CREATE TABLE events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    time REAL NOT NULL,
    name TEXT NOT NULL,
    data TEXT NOT NULL,
    source TEXT NOT NULL,
    depth INTEGER NOT NULL
);
CREATE TABLE handlers (
    name TEXT PRIMARY KEY,
    seen INTEGER NOT NULL,
    runs INTEGER NOT NULL,
    failed_at REAL,
    error TEXT
) WITHOUT ROWID
"""


class EventLog(Storage):
    """Sends events and finds them again.

    ::

        log = EventLog("~/.hallway/events")
        log.emit("lamp.on", {"room": "kitchen"})
        for event in log.follow("lamp.*"):
            print(event.name, event.data)

    Without a ``folder``, nobody else can take part, and everything is forgotten
    in the end. ``keep`` is how many events are kept.
    """

    what = "the log of events"
    TABLES = _TABLES

    def __init__(self, folder: str | None = None, *, keep: int = KEPT_EVENTS) -> None:
        from ..device.paths import expand_path

        self.folder = None if folder is None else os.path.abspath(expand_path(folder))
        super().__init__(None if self.folder is None else os.path.join(self.folder, "events.db"))
        self.keep = keep
        self._listeners: list[Callable[[], object]] = []

    # -- sending ---------------------------------------------------------

    def emit(
        self, name: str, data: dict[str, Any] | None = None, *, source: str = "", depth: int = 0
    ) -> Event:
        """Tell everybody that something has happened.

        ``source`` says who has sent it. Raises :class:`ToolError` if the name or
        the data cannot be used.
        """
        check_name(name)
        text = to_text(data or {})
        now = time.time()

        def action(db: sqlite3.Connection) -> int:
            added = db.execute(
                "INSERT INTO events (time, name, data, source, depth) VALUES (?, ?, ?, ?, ?)",
                (now, name, text, source, depth),
            )
            number = added.lastrowid or 0
            if number % _TIDY_EVERY == 0:
                db.execute("DELETE FROM events WHERE id <= ?", (number - self.keep,))
            return number

        self.open()
        event = Event(self._run(action, write=True), now, name, json.loads(text), source, depth)
        self.tell()
        return event

    def tell(self) -> None:
        """Let everybody who is waiting have a look."""
        for listener in list(self._listeners):
            listener()
        if self.persistent and self.folder is not None:
            try:
                # Others notice that a file was written to and closed. The one of
                # SQLite stays open.
                with open(os.path.join(self.folder, "news"), "wb"):
                    pass
            except OSError:
                pass

    # -- reading ---------------------------------------------------------

    def last_id(self) -> int:
        """The number of the latest event, even if it was removed already."""
        return self._number("SELECT seq FROM sqlite_sequence WHERE name = 'events'")

    def known(self, last: int) -> int:
        """``last``, or 0 if there was no such number yet.

        That is so if this file is a newer one than somebody remembers.
        """
        return last if last <= self.last_id() else 0

    def last_before(self, moment: float) -> int:
        """The number of the latest event that is older than ``moment``."""
        return self._number("SELECT max(id) FROM events WHERE time < ?", moment)

    def _number(self, query: str, *values: Any) -> int:
        self.open()
        row = self._run(lambda db: db.execute(query, values).fetchone(), write=False)
        return int(row[0] or 0) if row else 0

    def after(
        self, last: int, patterns: Iterable[str] = (), *, limit: int = _BATCH, since: float = 0.0
    ) -> list[Event]:
        """The first events after the one with the number ``last``.

        ``patterns`` are the names that count, all of them if there are none, and
        ``since`` is the time from which on they count.
        """
        return self._select("id > ? AND time >= ?", [last, since], patterns, "id", limit)

    def recent(self, *patterns: str, limit: int = 20) -> list[Event]:
        """The latest events, the last one at the end."""
        for pattern in patterns:
            check_pattern(pattern)
        return self._select("1", [], patterns, "id DESC", limit)[::-1]

    def _select(
        self, condition: str, values: list[Any], patterns: Iterable[str], order: str, limit: int
    ) -> list[Event]:
        names = list(patterns)
        if names and "*" not in names:
            condition += f" AND ({' OR '.join(['name GLOB ?'] * len(names))})"
            values = values + names
        query = (
            "SELECT id, time, name, data, source, depth FROM events "
            f"WHERE {condition} ORDER BY {order} LIMIT ?"
        )
        self.open()
        rows = self._run(lambda db: db.execute(query, (*values, limit)).fetchall(), write=False)
        return [
            Event(number, moment, name, json.loads(data), source, depth)
            for number, moment, name, data, source, depth in rows
        ]

    # -- waiting ---------------------------------------------------------

    def on_news(self, listener: Callable[[], object]) -> Callable[[], None]:
        """Call ``listener`` whenever this object has sent something. Returns a remover."""
        self._listeners.append(listener)

        def remove() -> None:
            if listener in self._listeners:
                self._listeners.remove(listener)

        return remove

    def watch(self, reactor: Reactor, listener: Callable[[], object]) -> Watcher | None:
        """Call ``listener`` whenever another program has sent something.

        It runs on the thread of the ``reactor``. Without a folder, nobody else can.
        """
        from ..registry.watch import Watcher

        self.open()  # creates the folder
        folder = self.folder
        if folder is None or not self.persistent:
            return None
        watcher = Watcher(reactor, listener, settle_seconds=0.0)
        watcher.start(lambda: [folder])
        return watcher

    def follow(
        self, *patterns: str, last: int | None = None, seconds: float | None = None
    ) -> Iterator[Event]:
        """Wait for events and return one after the other, also those of other programs.

        ``last`` is the number of the last event that is known. Without it, only
        what happens from now on counts. It ends if there was none for so many
        ``seconds``.
        """
        from ..transport.reactor import Reactor

        for pattern in patterns:
            check_pattern(pattern)
        known = self.last_id() if last is None else last
        return self._follow(patterns, known, seconds, Reactor("hallway-events"))

    def _follow(
        self, patterns: tuple[str, ...], last: int, seconds: float | None, reactor: Reactor
    ) -> Iterator[Event]:
        news = threading.Event()
        remove = self.on_news(news.set)
        watcher = self.watch(reactor, news.set)
        since = time.monotonic()
        try:
            while True:
                news.clear()
                newest = self.last_id()
                if newest < last:
                    last = 0  # the file was damaged, and a new one has begun
                found = self.after(last, patterns)
                for event in found:
                    last = event.id
                    yield event
                    since = time.monotonic()
                if not found:
                    last = newest
                    left = None if seconds is None else since + seconds - time.monotonic()
                    if left is not None and left <= 0:
                        return
                    news.wait(left)
        finally:
            remove()
            if watcher is not None:
                watcher.stop()

    # -- what handlers have dealt with -----------------------------------

    def handlers(self) -> dict[str, dict[str, Any]]:
        """What is known about each handler.

        ``seen`` is the last event it was called for, ``runs`` how often it was
        called, and ``error`` and ``failed_at`` what went wrong last.
        """
        columns = "name", "seen", "runs", "failed_at", "error"
        self.open()
        rows = self._run(
            lambda db: db.execute(f"SELECT {', '.join(columns)} FROM handlers").fetchall(),
            write=False,
        )
        return {row[0]: dict(zip(columns[1:], row[1:], strict=True)) for row in rows}

    def add_handler(self, name: str, seen: int, least: int = 0) -> int:
        """Remember a handler. Returns the last event that it has dealt with.

        For a new one that is ``seen``. For one that is known already, nothing changes,
        except that it does not get anything any more up to the event ``least``.
        """

        def action(db: sqlite3.Connection) -> int:
            db.execute(
                "INSERT INTO handlers (name, seen, runs) VALUES (?, ?, 0) "
                "ON CONFLICT (name) DO UPDATE SET seen = ? WHERE seen < ?",
                (name, max(seen, least), least, least),
            )
            row = db.execute("SELECT seen FROM handlers WHERE name = ?", (name,)).fetchone()
            return int(row[0])

        self.open()
        return self._run(action, write=True)

    def claim(self, name: str, seen: int, event: int) -> bool:
        """Let a handler have an event, unless another process was faster.

        ``seen`` is what it has dealt with before, as far as this process knows.
        """

        def action(db: sqlite3.Connection) -> bool:
            changed = db.execute(
                "UPDATE handlers SET seen = ?, runs = runs + 1 WHERE name = ? AND seen = ?",
                (event, name, seen),
            )
            return changed.rowcount == 1

        self.open()
        return self._run(action, write=True)

    def note_failure(self, name: str, error: str) -> None:
        """Remember what went wrong in a handler, for whoever looks into it later."""
        self.open()
        self._run(
            lambda db: db.execute(
                "UPDATE handlers SET failed_at = ?, error = ? WHERE name = ?",
                (time.time(), error, name),
            ),
            write=True,
        )
