"""SQLite files that several processes use, and that may fail.

Nothing that is kept in them is worth refusing service for. If a file is damaged
it is moved aside and started anew, and if it cannot be written (disk full,
read-only, no space for the journal) everything continues in memory.
"""

from __future__ import annotations

import os
import sqlite3
import threading
import time

from . import log

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable
    from typing import TypeVar

    T = TypeVar("T")

_log = log.get("storage")


class _Connection(sqlite3.Connection):
    """Closes itself if nobody holds it any more. Python complains if one is left open."""

    def __del__(self) -> None:
        self.close()


class Storage:
    """One file. A class that is derived from it says what the file contains."""

    #: What to call it in messages.
    what = "the storage"
    #: Written to the file. Increase it with every incompatible change.
    FORMAT = 1
    #: The statements that create the tables, separated by semicolons.
    TABLES = ""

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
                            "cannot use %s (%s); %s stays in memory", self.path, exc, self.what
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
            path,
            timeout=self._busy_seconds,
            isolation_level=None,
            check_same_thread=False,
            factory=_Connection,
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

    def _prepare(self, db: sqlite3.Connection) -> None:
        def found() -> int:
            return int(db.execute("PRAGMA user_version").fetchone()[0])

        if found() == 0:
            db.execute("BEGIN IMMEDIATE")
            if found() == 0:  # another process may have been faster
                for statement in self.TABLES.split(";"):
                    db.execute(statement)
                db.execute(f"PRAGMA user_version = {self.FORMAT}")
            db.execute("COMMIT")
        if found() != self.FORMAT:
            raise sqlite3.OperationalError("it was written by another version of Hallway")
        # Read something, because damage may show only then.
        for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall():
            db.execute(f"SELECT 1 FROM {name} LIMIT 1").fetchone()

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
        _log.error("%s failed (%s); %s continues in memory", self.path, exc, self.what)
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
                    raise sqlite3.ProgrammingError(f"{self.what} is closed")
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


def _is_damage(exc: BaseException) -> bool:
    """Tell a damaged file from one that merely cannot be used right now."""
    # Subclasses such as OperationalError stand for other problems.
    return type(exc) is sqlite3.DatabaseError
