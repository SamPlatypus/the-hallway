"""The SQLite file behind a registry.

It remembers three things: the definitions that every source has published,
with their earlier versions; settings; and which servers are running. Several
processes may use the same file.

What happens if the file is damaged or cannot be written is the same for all files
of Hallway: see :mod:`hallway.storage`.
"""

from __future__ import annotations

import json
import time

from .. import log
from ..storage import Storage

TYPE_CHECKING = False
if TYPE_CHECKING:
    import sqlite3
    from typing import Any

    #: kind, key, definition, extra
    Item = tuple[str, str, dict[str, Any], dict[str, Any]]

_log = log.get("registry")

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


class Store(Storage):
    what = "the registry"
    TABLES = _TABLES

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
