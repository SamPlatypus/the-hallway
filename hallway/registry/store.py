"""The SQLite file behind a registry.

It remembers three things: the definitions that every source has published,
with their earlier versions; settings; and which servers are running. Several
processes may use the same file.

Nothing in here is worth refusing service for. If the file is damaged it is
moved aside and started anew, and if it cannot be written (disk full, read-only,
no space for the journal) everything continues in memory.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time

from .. import log

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable
    from typing import Any, TypeVar

    T = TypeVar("T")
    #: kind, key, definition, extra
    Item = tuple[str, str, dict[str, Any], dict[str, Any]]

_log = log.get("registry")

#: Written to the file. Increase it with every incompatible change.
FORMAT = 1
KEPT_REVISIONS = 10

_TABLES = """
CREATE TABLE sources (
    id TEXT PRIMARY KEY,
    fingerprint TEXT,
    info TEXT NOT NULL,
    loaded_at REAL NOT NULL
) WITHOUT ROWID;
CREATE TABLE definitions (
    source TEXT NOT NULL,
    kind TEXT NOT NULL,
    key TEXT NOT NULL,
    revision INTEGER NOT NULL,
    live INTEGER NOT NULL,
    version TEXT NOT NULL,
    definition TEXT NOT NULL,
    extra TEXT NOT NULL,
    changes TEXT NOT NULL,
    changed_at REAL NOT NULL,
    PRIMARY KEY (source, kind, key, revision)
) WITHOUT ROWID;
CREATE TABLE settings (
    name TEXT PRIMARY KEY,
    value TEXT NOT NULL
) WITHOUT ROWID;
CREATE TABLE servers (
    instance TEXT PRIMARY KEY,
    record TEXT NOT NULL
) WITHOUT ROWID;
"""


class Record:
    """One version of a definition, as stored."""

    __slots__ = (
        "changed_at",
        "changes",
        "definition",
        "extra",
        "key",
        "kind",
        "live",
        "revision",
        "version",
    )

    def __init__(self, row: tuple[Any, ...]) -> None:
        self.kind: str = row[0]
        self.key: str = row[1]
        #: Counts every change, starting at 1.
        self.revision: int = row[2]
        #: Whether the source still publishes this.
        self.live = bool(row[3])
        #: The semantic version, derived from what changed.
        self.version: str = row[4]
        self.definition: dict[str, Any] = json.loads(row[5])
        self.extra: dict[str, Any] = json.loads(row[6])
        #: What changed since the revision before.
        self.changes: list[str] = json.loads(row[7])
        self.changed_at: float = row[8]


_COLUMNS = "kind, key, revision, live, version, definition, extra, changes, changed_at"


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


class Store:
    def __init__(self, path: str | None = None, *, busy_seconds: float = 3.0) -> None:
        self.path = None if path is None else os.path.abspath(os.path.expanduser(path))
        self._busy_seconds = busy_seconds
        self._lock = threading.RLock()
        self._db: sqlite3.Connection | None = None
        self._data_version = 0
        #: Whether changes reach the file.
        self.persistent = False

    # -- opening and closing ---------------------------------------------

    def open(self) -> None:
        with self._lock:
            if self._db is not None:
                return
            if self.path is None:
                self._db = self._connect(":memory:")
                return
            repaired = False
            deadline = time.monotonic() + self._busy_seconds
            while True:
                try:
                    self._db = self._connect(self.path)
                    self.persistent = True
                    self._data_version = self._read_data_version()
                    return
                except (sqlite3.Error, OSError) as exc:
                    if _is_damage(exc) and not repaired:
                        repaired = True
                        self._move_aside(exc)
                    elif "locked" in str(exc) and time.monotonic() < deadline:
                        # Another process is just creating the file. SQLite
                        # does not wait by itself in that case.
                        time.sleep(0.05)
                    else:
                        _log.warning(
                            "cannot use %s (%s); the registry stays in memory", self.path, exc
                        )
                        break
            self._db = self._connect(":memory:")

    def close(self) -> None:
        with self._lock:
            db, self._db = self._db, None
            self.persistent = False
        if db is not None:
            db.close()

    def _connect(self, path: str) -> sqlite3.Connection:
        if path != ":memory:":
            os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
            # Create the file ourselves, so that only the owner can read it.
            os.close(os.open(path, os.O_RDWR | os.O_CREAT, 0o600))
        db = sqlite3.connect(
            path, timeout=self._busy_seconds, isolation_level=None, check_same_thread=False
        )
        try:
            db.execute("PRAGMA cache_size = -256")  # KiB; the default is 2 MiB
            if path != ":memory:":
                # Not every file system supports the write-ahead log, which
                # needs shared memory. SQLite then keeps its older method.
                db.execute("PRAGMA journal_mode = WAL").fetchone()
                db.execute("PRAGMA synchronous = NORMAL")
            self._prepare(db)
        except BaseException:
            db.close()
            raise
        return db

    @staticmethod
    def _prepare(db: sqlite3.Connection) -> None:
        def found() -> int:
            return int(db.execute("PRAGMA user_version").fetchone()[0])

        if found() == 0:
            db.execute("BEGIN IMMEDIATE")
            if found() == 0:  # another process may have been faster
                for statement in _TABLES.split(";"):
                    db.execute(statement)
                db.execute(f"PRAGMA user_version = {FORMAT}")
            db.execute("COMMIT")
        if found() != FORMAT:
            raise sqlite3.OperationalError("it was written by another version of Hallway")
        # Read something, because damage may show only then.
        db.execute("SELECT count(*) FROM sources").fetchone()

    def _move_aside(self, exc: Exception) -> None:
        assert self.path is not None
        aside = self.path + ".damaged"
        _log.error("%s is damaged (%s); it was renamed to %s", self.path, exc, aside)
        for ending in ("-wal", "-shm"):
            try:
                os.unlink(self.path + ending)
            except OSError:
                pass
        os.replace(self.path, aside)

    def _continue_in_memory(self, exc: sqlite3.Error) -> None:
        """Called when the file fails while it is in use."""
        assert self._db is not None
        _log.error("%s failed (%s); the registry continues in memory", self.path, exc)
        failed, self._db = self._db, self._connect(":memory:")
        self.persistent = False
        if _is_damage(exc):
            failed.close()
            try:
                self._move_aside(exc)
            except OSError:
                pass
            return
        try:
            failed.backup(self._db)
        except sqlite3.Error:
            self._db.close()
            self._db = self._connect(":memory:")
        failed.close()

    # -- running statements ----------------------------------------------

    def _run(self, action: Callable[[sqlite3.Connection], T], *, write: bool) -> T:
        """Run ``action`` on the database, in memory if the file fails."""
        with self._lock:
            while True:
                if self._db is None:
                    raise sqlite3.ProgrammingError("the registry is closed")
                try:
                    if not write:
                        return action(self._db)
                    self._db.execute("BEGIN IMMEDIATE")
                    try:
                        value = action(self._db)
                        self._db.execute("COMMIT")
                    except BaseException:
                        if self._db.in_transaction:
                            self._db.execute("ROLLBACK")
                        raise
                    return value
                except sqlite3.Error as exc:
                    if not self.persistent:
                        raise
                    self._continue_in_memory(exc)

    def _read_data_version(self) -> int:
        assert self._db is not None
        return int(self._db.execute("PRAGMA data_version").fetchone()[0])

    def changed_elsewhere(self) -> bool:
        """Whether another process has written since the last call."""
        if not self.persistent:
            return False
        with self._lock:
            current = self._run(lambda db: self._read_data_version(), write=False)
            changed = current != self._data_version
            self._data_version = current
            return changed

    # -- definitions -----------------------------------------------------

    def load(self, source: str, fingerprint: str) -> tuple[dict[str, Any], list[Record]] | None:
        """What a source published, if its fingerprint is still the same."""

        def action(db: sqlite3.Connection) -> tuple[dict[str, Any], list[Record]] | None:
            row = db.execute(
                "SELECT info FROM sources WHERE id = ? AND fingerprint = ?", (source, fingerprint)
            ).fetchone()
            return None if row is None else (json.loads(row[0]), self._live(db, source))

        return self._run(action, write=False)

    @staticmethod
    def _live(db: sqlite3.Connection, source: str) -> list[Record]:
        rows = db.execute(
            f"SELECT {_COLUMNS} FROM definitions WHERE source = ? AND live = 1", (source,)
        )
        return [Record(row) for row in rows]

    def save(
        self,
        source: str,
        fingerprint: str | None,
        info: dict[str, Any],
        items: list[Item],
    ) -> list[Record]:
        """Store what a source publishes now. Returns it with version numbers."""
        wanted = {
            (kind, key): (_dump(definition), _dump(extra)) for kind, key, definition, extra in items
        }
        stored_info = _dump(info)

        def unchanged(db: sqlite3.Connection) -> list[Record] | None:
            """Avoid writing to flash memory if everything is the same."""
            row = db.execute(
                "SELECT fingerprint, info FROM sources WHERE id = ?", (source,)
            ).fetchone()
            live = self._live(db, source)
            current = {
                (record.kind, record.key): (_dump(record.definition), _dump(record.extra))
                for record in live
            }
            return live if row == (fingerprint, stored_info) and current == wanted else None

        def action(db: sqlite3.Connection) -> list[Record]:
            now = time.time()
            db.execute(
                "INSERT OR REPLACE INTO sources VALUES (?, ?, ?, ?)",
                (source, fingerprint, stored_info, now),
            )
            db.execute("UPDATE definitions SET live = 0 WHERE source = ?", (source,))
            for (kind, key), (definition, extra) in wanted.items():
                self._save_one(db, source, kind, key, definition, extra, now)
            return self._live(db, source)

        with self._lock:
            known = self._run(unchanged, write=False)
            return self._run(action, write=True) if known is None else known

    @staticmethod
    def _save_one(
        db: sqlite3.Connection,
        source: str,
        kind: str,
        key: str,
        definition: str,
        extra: str,
        now: float,
    ) -> None:
        latest = db.execute(
            "SELECT revision, version, definition FROM definitions "
            "WHERE source = ? AND kind = ? AND key = ? ORDER BY revision DESC LIMIT 1",
            (source, kind, key),
        ).fetchone()
        if latest is not None and latest[2] == definition:
            db.execute(
                "UPDATE definitions SET live = 1, extra = ? "
                "WHERE source = ? AND kind = ? AND key = ? AND revision = ?",
                (extra, source, kind, key, latest[0]),
            )
            return
        from . import compat

        if latest is None:
            revision, version, messages = 1, compat.FIRST_VERSION, []
        else:
            changes = compat.compare(kind, json.loads(latest[2]), json.loads(definition))
            revision = latest[0] + 1
            version = compat.next_version(latest[1], changes)
            messages = [change.message for change in changes]
            _log.info("%s %s is now %s: %s", kind, key, version, "; ".join(messages) or "reordered")
        db.execute(
            "INSERT INTO definitions VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?, ?)",
            (source, kind, key, revision, version, definition, extra, _dump(messages), now),
        )
        db.execute(
            "DELETE FROM definitions WHERE source = ? AND kind = ? AND key = ? AND revision <= ?",
            (source, kind, key, revision - KEPT_REVISIONS),
        )

    def forget(self, source: str) -> None:
        """A source is gone. Earlier versions stay, in case it returns."""

        def action(db: sqlite3.Connection) -> None:
            db.execute("DELETE FROM sources WHERE id = ?", (source,))
            db.execute("UPDATE definitions SET live = 0 WHERE source = ?", (source,))

        self._run(action, write=True)

    def history(self, source: str, kind: str, key: str) -> list[Record]:
        """All stored versions of a definition, the latest first."""

        def action(db: sqlite3.Connection) -> list[Record]:
            rows = db.execute(
                f"SELECT {_COLUMNS} FROM definitions "
                "WHERE source = ? AND kind = ? AND key = ? ORDER BY revision DESC",
                (source, kind, key),
            )
            return [Record(row) for row in rows]

        return self._run(action, write=False)

    # -- settings --------------------------------------------------------

    def settings(self, prefix: str = "") -> dict[str, Any]:
        """All settings whose name starts with ``prefix``, without the prefix."""

        def action(db: sqlite3.Connection) -> dict[str, Any]:
            rows = db.execute(
                "SELECT name, value FROM settings WHERE substr(name, 1, ?) = ?",
                (len(prefix), prefix),
            )
            return {name[len(prefix) :]: json.loads(value) for name, value in rows}

        return self._run(action, write=False)

    def set_setting(self, name: str, value: Any) -> None:
        """Store a setting. ``None`` removes it."""

        def action(db: sqlite3.Connection) -> None:
            if value is None:
                db.execute("DELETE FROM settings WHERE name = ?", (name,))
            else:
                db.execute("INSERT OR REPLACE INTO settings VALUES (?, ?)", (name, _dump(value)))

        self._run(action, write=True)

    # -- running servers -------------------------------------------------

    def servers(self) -> dict[str, dict[str, Any]]:
        def action(db: sqlite3.Connection) -> dict[str, dict[str, Any]]:
            rows = db.execute("SELECT instance, record FROM servers")
            return {instance: json.loads(record) for instance, record in rows}

        return self._run(action, write=False)

    def set_server(self, instance: str, record: dict[str, Any] | None) -> None:
        """Add or replace the record of a server. ``None`` removes it."""

        def action(db: sqlite3.Connection) -> None:
            if record is None:
                db.execute("DELETE FROM servers WHERE instance = ?", (instance,))
            else:
                db.execute(
                    "INSERT OR REPLACE INTO servers VALUES (?, ?)", (instance, _dump(record))
                )

        self._run(action, write=True)


def _is_damage(exc: BaseException) -> bool:
    """Tell a damaged file from one that merely cannot be used right now."""
    # Subclasses such as OperationalError stand for other problems.
    return type(exc) is sqlite3.DatabaseError
