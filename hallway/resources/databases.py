"""SQLite databases on the phone as resources, and a tool to query them.

A database can only be read. That is ensured three times: SQLite opens the file
for reading, it refuses every statement that would change something, and the
statements are limited to queries. Other programs can keep using the file.
"""

from __future__ import annotations

import os
import re
import sqlite3
import time
from urllib.parse import quote

from ..device.paths import expand_path, why_not
from ..errors import ConfigError, NotFound, ToolError
from ..kit.context import Context
from ..kit.reply import Reply
from ..kit.table import MAX_TEXT, to_csv, to_dicts, to_text
from .resource import Resource

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Sequence
    from typing import Any

    from ..tools.tool import Tool

#: Rows of one page of a table.
PAGE = 100
MAX_ROWS = 1000
MAX_COUNTED = 100_000
#: Rows that a query returns to a model.
MAX_RESULT_ROWS = 50
QUERY_SECONDS = 10.0
#: How long to wait for a program that is writing at the moment.
_BUSY_SECONDS = 2.0
#: How often SQLite asks whether it may continue, in steps of its virtual machine.
_STEPS = 10_000
_MAX_CELL = 1_000_000
#: What the note after the rows needs.
_NOTE_CHARS = 100
_LIMIT_LENGTH = 0  # SQLITE_LIMIT_LENGTH, which Python knows only since 3.11
#: What a query may do. Everything else is refused, such as ATTACH and PRAGMA.
_ALLOWED = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_RECURSIVE}
#: Functions that could load code or say something about the system.
_FORBIDDEN_FUNCTIONS = {"load_extension", "fts3_tokenizer", "readfile", "writefile", "edit"}
#: Functions that are used like tables, and have no data of their own.
_TABLE_FUNCTIONS = {"json_each", "json_tree", "generate_series"}


class SharedDatabase:
    """One SQLite file that clients may read."""

    def __init__(
        self,
        path: str,
        name: str = "",
        *,
        description: str | None = None,
        tables: Sequence[str] | None = None,
    ) -> None:
        full = os.path.realpath(expand_path(path))
        problem = why_not(full)
        if problem is None and not os.path.isfile(full):
            problem = "It is not a file"
        if problem is not None:
            raise ConfigError(f"the database {path} cannot be shared. {problem}")
        with open(full, "rb") as file:
            if file.read(16) not in (b"SQLite format 3\0", b""):
                raise ConfigError(f"{path} is not an SQLite database")
        self.path = full
        self.name = name or os.path.basename(full).partition(".")[0] or "database"
        self.description = description
        #: Only these tables and views can be seen, or all if it is None.
        self.tables = None if tables is None else {table.lower() for table in tables}
        #: The tables of full-text indexes, all views, and everything there is.
        self._helpers: set[str] = set()
        self._views: set[str] = set()
        self._existing: set[str] = set()
        self._schema: tuple[tuple[Any, ...], dict[str, Table]] | None = None

    def __repr__(self) -> str:
        return f"<{type(self).__name__} {self.name}: {self.path}>"

    # -- access ----------------------------------------------------------

    def connect(self, ctx: Context | None = None) -> sqlite3.Connection:
        """Open the file for reading only."""
        try:
            return self._open("mode=ro", ctx)
        except sqlite3.OperationalError as exc:
            # A database in WAL mode needs files next to it, and a folder that
            # cannot be written to does not allow them.
            wal = self.path + "-wal"
            if os.path.exists(wal) and os.path.getsize(wal):
                raise ToolError(f"The database {self.name} cannot be opened: {exc}") from exc
            return self._open("mode=ro&immutable=1", ctx)

    def _open(self, options: str, ctx: Context | None) -> sqlite3.Connection:
        db = sqlite3.connect(
            f"file:{quote(self.path)}?{options}",
            uri=True,
            timeout=_BUSY_SECONDS,
            isolation_level=None,
            check_same_thread=False,
        )
        try:
            db.execute("PRAGMA query_only = 1")
            db.execute("PRAGMA trusted_schema = 0")
            db.execute("SELECT count(*) FROM sqlite_master").fetchone()
        except sqlite3.Error:
            db.close()
            raise
        db.text_factory = _text
        if hasattr(db, "setlimit"):  # since Python 3.11
            db.setlimit(_LIMIT_LENGTH, _MAX_CELL)
        until = time.monotonic() + QUERY_SECONDS
        if ctx is not None and ctx.time_left is not None:
            until = min(until, time.monotonic() + ctx.time_left - 0.5)
        db.set_progress_handler(lambda: time.monotonic() > until, _STEPS)
        return db

    def schema(self) -> dict[str, Table]:
        """The tables and views. Read again only if the file has changed."""
        status = os.stat(self.path)
        stamp = status.st_ino, status.st_size, status.st_mtime_ns
        known = self._schema
        if known is not None and known[0] == stamp:
            return known[1]
        db = self.connect()
        try:
            kinds = dict(
                db.execute(
                    "SELECT name, type FROM sqlite_master WHERE type IN ('table', 'view') "
                    "AND name NOT LIKE 'sqlite!_%' ESCAPE '!' ORDER BY rowid"
                ).fetchall()
            )
            found = {}
            for name, kind in kinds.items():
                if self.tables is None or name.lower() in self.tables:
                    found[name] = Table(db, name, kind)
        finally:
            db.close()
        helpers = _helper_tables(kinds)
        self._helpers = {name.lower() for name in helpers}
        self._views = {name.lower() for name, kind in kinds.items() if kind == "view"}
        self._existing = {name.lower() for name in kinds}
        tables = {name: table for name, table in found.items() if name not in helpers}
        self._schema = stamp, tables
        return tables

    def table(self, name: str) -> Table:
        tables = self.schema()
        for known, table in tables.items():
            if known.lower() == name.lower():
                return table
        raise NotFound(f"There is no table {name} in {self.name}. Tables: {', '.join(tables)}")

    def authorize(
        self, action: int, first: str | None, second: str | None, _: str | None, view: str | None
    ) -> int:
        """Called by SQLite for everything that a statement is going to do."""
        if action == sqlite3.SQLITE_PRAGMA:
            allowed = first == "data_version"  # a full-text index asks for it
        elif action == sqlite3.SQLITE_FUNCTION:
            allowed = second not in _FORBIDDEN_FUNCTIONS
        elif action == sqlite3.SQLITE_READ and first and self.tables is not None:
            allowed = self._may_read(self.tables, first.lower(), second, (view or "").lower())
        else:
            allowed = action in _ALLOWED
        return sqlite3.SQLITE_OK if allowed else sqlite3.SQLITE_DENY

    def _may_read(self, tables: set[str], name: str, column: str | None, view: str) -> bool:
        """Whether a query may read a table if only some are shared."""
        if name in tables or name in self._helpers or name in _TABLE_FUNCTIONS:
            return True
        # A shared view may use everything. One that is not shared is refused
        # itself. See check() for a way to imitate a view.
        if view in self._views:
            return True
        # What WITH defines is also reported if no column of it is used.
        return not column and name not in self._existing and not name.startswith("sqlite_")

    def check(self, sql: str) -> None:
        """Refuse what :meth:`authorize` would not see through."""
        # SQLite calls the part of a WITH clause by its name, in the same way as
        # a view. With the name of a view, it could read what is not shared.
        if self.tables is not None and self._views and re.search(r"\bwith\b", sql, re.IGNORECASE):
            raise ToolError("WITH cannot be used with this database. Use a subquery instead.")

    # -- as resources ----------------------------------------------------

    def resources(self) -> list[Resource]:
        return [_Database(self), _TableTemplate(self), _RowTemplate(self)]


class Table:
    """What is known about a table: its columns and how to find a row."""

    def __init__(self, db: sqlite3.Connection, name: str, kind: str) -> None:
        self.name = name
        self.is_view = kind == "view"
        self.columns: list[tuple[str, str]] = []
        keys = {}
        # Only this pragma also knows generated columns, as "hidden" ones.
        for _, column, type_name, _, _, key, hidden in db.execute(
            f"PRAGMA table_xinfo({quoted(name)})"
        ).fetchall():
            if hidden != 1:
                self.columns.append((column, type_name))
            if key:
                keys[key] = column
        self.links = {
            row[3]: (row[2], row[4])
            for row in db.execute(f"PRAGMA foreign_key_list({quoted(name)})").fetchall()
        }
        #: The column that identifies a row, or None if there is no single one.
        self.key: str | None = keys[1] if len(keys) == 1 else None
        if self.key is None and not self.is_view:
            try:
                db.execute(f"SELECT rowid FROM {quoted(name)} LIMIT 0")
                self.key = "rowid"
            except sqlite3.Error:
                pass  # a table without row numbers

    def describe(self) -> str:
        """The table in one line, the way models know it from SQL."""
        parts = []
        for name, type_name in self.columns:
            text = f"{name} {type_name}".strip()
            if name == self.key:
                text += " PRIMARY KEY"
            if name in self.links:
                table, column = self.links[name]
                text += f" -> {table}" + (f".{column}" if column else "")
            parts.append(text)
        return f"{self.name}({', '.join(parts)})"

    def selection(self) -> str:
        """All columns, but only the size of pictures and the like.

        SQLite then does not even load them.
        """
        return ", ".join(
            f"CASE typeof({name}) WHEN 'blob' THEN '[' || length({name}) || ' bytes]' "
            f"ELSE {name} END AS {name}"
            for name in (quoted(column) for column, _ in self.columns)
        )


class _Database(Resource):
    """The overview of a database."""

    abstract = True
    has_tool = True
    mime_type = "text/plain"

    def __init__(self, database: SharedDatabase) -> None:
        self.uri = f"db://{quote(database.name, safe='')}"
        self.name = database.name
        self.description = database.description or f"The tables of the database {database.name}"
        self.watch = [database.path, database.path + "-wal"]
        self._database = database
        super().__init__()

    def read(self) -> str:
        """One line for each table, with the number of rows."""
        database = self._database
        lines = []
        db = database.connect()
        try:
            for table in database.schema().values():
                count = "view" if table.is_view else _count(db, table.name)
                lines.append(f"{table.describe()}  -- {count}")
        finally:
            db.close()
        return "\n".join(lines) or "[no tables]"


class _TableTemplate(Resource):
    """The rows of a table, page by page."""

    abstract = True
    has_tool = True
    mime_type = "text/csv"

    def __init__(self, database: SharedDatabase) -> None:
        self.uri = f"db://{quote(database.name, safe='')}/{{table}}{{?limit,offset}}"
        self.name = f"{database.name} table"
        self.description = f"The rows of a table in {database.name}, {PAGE} at a time"
        self.watch = [database.path, database.path + "-wal"]
        self.index = lambda: list(database.schema())
        self._database = database
        super().__init__()

    def read(self, table: str, limit: int = PAGE, offset: int = 0) -> str:
        found = self._database.table(table)
        db = self._database.connect()
        try:
            cursor = db.execute(
                f"SELECT {found.selection()} FROM {quoted(found.name)} LIMIT ? OFFSET ?",
                (max(0, min(limit, MAX_ROWS)), max(0, offset)),
            )
            return to_csv([column[0] for column in cursor.description], cursor)
        except sqlite3.Error as exc:
            raise explain(exc, self._database, "") from exc
        finally:
            db.close()


class _RowTemplate(Resource):
    """One row of a table."""

    abstract = True
    has_tool = True
    mime_type = "application/json"

    def __init__(self, database: SharedDatabase) -> None:
        self.uri = f"db://{quote(database.name, safe='')}/{{table}}/{{key}}"
        self.name = f"{database.name} row"
        self.description = f"One row of a table in {database.name}, by its primary key"
        self.watch = [database.path, database.path + "-wal"]
        self.check_paths = False  # a key may contain anything
        self.choices = {"table": lambda: list(database.schema())}
        self._database = database
        super().__init__()

    def read(self, table: str, key: str) -> dict[str, object] | None:
        found = self._database.table(table)
        if found.key is None:
            raise ToolError(f"The rows of {found.name} have no key to find them by")
        db = self._database.connect()
        try:
            # SQLite converts the text if the column contains numbers.
            cursor = db.execute(
                f"SELECT {found.selection()} FROM {quoted(found.name)} "
                f"WHERE {quoted(found.name)}.{quoted(found.key)} = ? LIMIT 1",
                (key,),
            )
            row = cursor.fetchone()
            if row is None:
                return None
            names = [column[0] for column in cursor.description]
            return dict(zip(names, row, strict=True))
        except sqlite3.Error as exc:
            raise explain(exc, self._database, "") from exc
        finally:
            db.close()


# -- the tool ------------------------------------------------------------


class Databases:
    """All shared databases of a server, and the tool to query them.

    ``max_text`` is how many characters the rows may have.
    """

    def __init__(self, *, max_text: int = 16_000) -> None:
        self.databases: list[SharedDatabase] = []
        self.max_text = max_text

    def add(self, database: SharedDatabase) -> None:
        if any(other.name.lower() == database.name.lower() for other in self.databases):
            raise ConfigError(
                f"two databases are called {database.name}; give one of them another name"
            )
        self.databases = [*self.databases, database]

    def tools(self) -> list[Tool]:
        from ..tools.tool import FunctionTool

        lines = ["Runs a SELECT query on an SQLite database and returns the rows."]
        room = 1200
        for database in self.databases:
            if len(self.databases) > 1:
                lines.append(f"Database {database.name}:")
            for table in database.schema().values():
                line = table.describe()
                if room - len(line) < 0:
                    lines.append("... more tables: SELECT name FROM sqlite_master")
                    break
                room -= len(line)
                lines.append(line)
        return [
            FunctionTool(
                self.query_database,
                description="\n".join(lines),
                read_only=True,
                open_world=False,
            )
        ]

    def query_database(self, sql: str, ctx: Context, database: str = "") -> str:
        """
        Args:
            sql: One SELECT statement
            database: Its name, if there are several
        """
        chosen = self._choose(database)
        sql = clean(sql)
        db = chosen.connect()
        try:
            chosen.schema()  # before the restrictions apply
            chosen.check(sql)
            db.set_authorizer(chosen.authorize)
            try:
                cursor = db.execute(sql)
                if cursor.description is None:
                    raise ToolError("This database can only be read. Use a SELECT statement.")
                names = [column[0] for column in cursor.description]
                if ctx.wants_data:
                    return _complete(names, cursor)
                room = min(self.max_text, ctx.max_text - _NOTE_CHARS)
                text, count, is_all = to_text(names, cursor, MAX_RESULT_ROWS, room)
            except (sqlite3.Error, sqlite3.Warning) as exc:
                raise explain(exc, chosen, sql) from exc
        finally:
            db.close()
        if not count:
            return _nothing(names)
        if not is_all:
            text += f"\n[Only the first {count} rows. Use WHERE, LIMIT or count(*).]"
        return text

    def _choose(self, name: str) -> SharedDatabase:
        wanted = name.strip().lower()
        for database in self.databases:
            if wanted in (database.name.lower(), os.path.basename(database.path).lower()):
                return database
        if len(self.databases) == 1:
            return self.databases[0]
        names = ", ".join(database.name for database in self.databases)
        raise ToolError(f"Which database? There are: {names}.")


def _complete(names: list[str], cursor: sqlite3.Cursor) -> Reply:
    """All rows, for a prompt or another tool, which would not notice that some are missing."""
    rows = cursor.fetchmany(MAX_ROWS + 1)
    if len(rows) > MAX_ROWS:
        raise ToolError(f"This has more than {MAX_ROWS} rows. Ask for fewer, with WHERE or LIMIT.")
    text = to_text(names, rows, MAX_ROWS, MAX_TEXT)[0] if rows else _nothing(names)
    return Reply(text, data=to_dicts(names, rows))


def _nothing(names: list[str]) -> str:
    return f"No rows. (Columns: {', '.join(names)})"


def clean(sql: str) -> str:
    """Take off what models like to put around a statement."""
    sql = sql.strip()
    if sql.startswith("```"):
        sql = sql.strip("`").strip()
        if sql[:3].lower() == "sql":
            sql = sql[3:]
    return sql.strip().rstrip(";").strip()


def explain(exc: BaseException, database: SharedDatabase, sql: str) -> ToolError:
    """Why a query failed, with what a model needs to correct it."""
    text = str(exc)
    if "interrupted" in text:
        return ToolError(
            f"The query took longer than {QUERY_SECONDS:.0f} seconds. Read fewer rows with WHERE."
        )
    if "not authorized" in text or "prohibited" in text or "readonly" in text:
        return ToolError(
            f"This is not allowed: {text}. The database can only be read, with SELECT."
        )
    if "one statement" in text:
        return ToolError("Only one statement at a time is possible.")
    if "too big" in text:
        return ToolError(
            "One of the texts or files in it is too large. Leave out its column, or use "
            "length(column)."
        )
    hint = ""
    if "no such column" in text or "no such table" in text:
        tables = database.schema()
        used = [table for name, table in tables.items() if name.lower() in sql.lower()]
        shown = [table.describe() for table in (used or tables.values())][:8]
        hint = " There are: " + "; ".join(shown)
        name = re.search(r"no such table: (\S+)$", text)
        if name is not None:
            # "calendar" may be the file "calendar.txt". Without this, models give up.
            hint += f". If {name[1]} is a file or a note, use another tool to find it"
    return ToolError(f"The query cannot be used: {text}.{hint}")


def quoted(name: str) -> str:
    """A name inside of a statement."""
    return '"' + name.replace('"', '""') + '"'


def _text(data: bytes) -> str:
    """Texts that some other program has written, not always in UTF-8."""
    return data.decode("utf-8", "replace")


def _count(db: sqlite3.Connection, name: str) -> str:
    """How many rows a table has, without reading all of a huge one."""
    try:
        (count,) = db.execute(
            f"SELECT count(*) FROM (SELECT 1 FROM {quoted(name)} LIMIT {MAX_COUNTED + 1})"
        ).fetchone()
    except sqlite3.Error:
        return "unknown number of rows"
    if count > MAX_COUNTED:
        return f"more than {MAX_COUNTED} rows"
    return "1 row" if count == 1 else f"{count} rows"


def _helper_tables(tables: dict[str, Any]) -> set[str]:
    """Tables in which a full-text index keeps its own data."""
    endings = ("_data", "_idx", "_content", "_docsize", "_config", "_segments", "_segdir", "_stat")
    found = set()
    for name in tables:
        for ending in endings:
            base = name.removesuffix(ending)
            if base != name and base in tables and f"{base}_config" in tables:
                found.add(name)
    return found
