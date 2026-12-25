"""Sends events when files in a folder appear, change or go away.

::

    "scans": {"use": "folder", "path": "documents:Scans", "pattern": "*.pdf"}

Then ``scans.added`` happens with the ``path`` of every new file, also for those
that came while the server was not running.
"""

from __future__ import annotations

import os
import threading
import time
from fnmatch import fnmatchcase
from typing import Annotated, Any

from ..device.paths import expand_path, is_shared, shorten, why_not
from ..errors import ToolError
from ..kit.hints import Field
from ..storage import Storage
from .base import Connector

TYPE_CHECKING = False
if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Iterable

    #: The time of the last change, and the size.
    Stamp = tuple[int, int]

#: A file counts when nobody has written to it for so long.
SETTLE_SECONDS = 1.0
#: In the storage that apps share, Android may not report every change.
SHARED_SECONDS = 300.0
#: Looking at a large folder takes a while. This is how many times longer it waits
#: until it looks again.
_REST = 20
#: More files cost too much memory and time.
MAX_FILES = 20_000
#: Whoever handles the events has to keep up when a whole album is copied.
_MAX_AT_ONCE = 50
#: Files that are still being downloaded.
_UNFINISHED = (".part", ".partial", ".crdownload", ".download", ".opdownload", ".tmp")


class Folder(Connector):
    """Sends events when files in a folder appear, change or go away."""

    sends = ("added", "changed", "removed")

    path: Annotated[
        str, Field("Such as downloads: or documents:Scans", min_length=1, format="path")
    ]
    pattern: Annotated[str | list[str], Field("Which files, such as *.pdf,*.jpg")] = "*"
    deep: Annotated[bool, Field("Whether the folders inside belong to it")] = False
    every: Annotated[
        float | None, Field("Also look after so many seconds, if changes are not noticed")
    ] = None

    def __init__(self, **settings: Any) -> None:
        super().__init__(**settings)
        self._root = ""
        given = self.pattern.split(",") if isinstance(self.pattern, str) else self.pattern
        self._patterns = [each.strip().lower() for each in given]
        self._folders: list[str] = []
        self._known: dict[str, Stamp] = {}
        #: What has just changed, and when that was noticed.
        self._fresh: dict[str, tuple[Stamp | None, float]] = {}

    def open(self) -> None:
        """Say at once if the folder is not there."""
        self._root = os.path.realpath(expand_path(self.path))
        problem = why_not(self._root)
        if problem is not None or not os.path.isdir(self._root):
            raise ToolError(f"{self.path}: {problem or 'this is not a folder'}")

    def watch(self) -> None:
        from ..registry.watch import Watcher

        self._fresh = {}
        memory = _Memory(os.path.join(self.data_dir, "files.db") if self.data_dir else None)
        memory.open()
        news = threading.Event()
        watcher = None
        try:
            started = time.monotonic()
            files, self._folders = self._scan()
            known = memory.load(self._plan())
            if known is None:
                known = files  # what is there already is not new
                memory.start(self._plan(), files)
            self._known = known
            assert self.server is not None
            watcher = Watcher(self.server.reactor, news.set)
            watcher.start(lambda: self._folders)
            while not self._end.cancelled:
                pause = self._compare(files, memory)
                rest = _REST * (time.monotonic() - started)
                # Whoever is woken by every change of a busy folder does nothing else.
                if self.wait(min(rest, 60.0)):
                    return
                forget = self._end.on_cancel(news.set)
                news.wait(pause)
                forget()
                news.clear()
                started = time.monotonic()
                files, folders = self._scan()
                if folders != self._folders:
                    self._folders = folders
                    watcher.refresh()
        finally:
            if watcher is not None:
                watcher.stop()
            memory.close()

    def facts(self) -> dict[str, Any]:
        return {"path": shorten(self._root), "files": len(self._known)} if self._root else {}

    def _plan(self) -> str:
        """If this changes, all files are other ones."""
        return "\n".join([self._root, *self._patterns, str(self.deep)])

    # -- looking -----------------------------------------------------------

    def _scan(self) -> tuple[dict[str, Stamp], list[str]]:
        """All files that count, by their path inside, and the folders to watch."""
        files: dict[str, Stamp] = {}
        folders = []
        waiting = [""]
        while waiting:
            folder = waiting.pop()
            full = os.path.join(self._root, folder)
            try:
                with os.scandir(full) as entries:
                    folders.append(full)
                    for entry in entries:
                        self._take(entry, folder, files, waiting)
            except OSError as exc:
                if not folder:
                    raise ToolError(f"{self.path}: {why_not(full, exc)}") from exc
                # Nobody knows what is in there now, so nothing has changed.
                begin = os.path.join(folder, "")
                files.update((p, s) for p, s in self._known.items() if p.startswith(begin))
        return files, folders

    def _take(
        self, entry: os.DirEntry[str], folder: str, files: dict[str, Stamp], waiting: list[str]
    ) -> None:
        name = entry.name
        if name.startswith(".") or not _is_text(name):
            return
        inside = os.path.join(folder, name)
        try:
            if self.deep and entry.is_dir(follow_symlinks=False):
                waiting.append(inside)
            elif self._counts(name) and entry.is_file():
                status = entry.stat()
                files[inside] = (status.st_mtime_ns, status.st_size)
        except OSError:
            return  # it has just gone away
        if len(files) > MAX_FILES:
            raise ToolError(
                f"{self.path}: there are more than {MAX_FILES} files. Choose a smaller folder, or "
                "fewer files with pattern"
            )

    def _counts(self, name: str) -> bool:
        name = name.lower()
        return not name.endswith(_UNFINISHED) and any(
            fnmatchcase(name, pattern) for pattern in self._patterns
        )

    def _compare(self, files: dict[str, Stamp], memory: _Memory) -> float | None:
        """Send events for what is different. Returns when to look again.

        A file has to look the same twice, so that nobody gets half of one.
        """
        now = time.monotonic()
        different = {path for path, stamp in files.items() if self._known.get(path) != stamp}
        different.update(self._known.keys() - files.keys())
        fresh: dict[str, tuple[Stamp | None, float]] = {}
        settled: list[str] = []
        for path in sorted(different):
            stamp = files.get(path)
            before = self._fresh.get(path)
            if before is None or before[0] != stamp:
                fresh[path] = stamp, now
            elif now - before[1] < SETTLE_SECONDS or len(settled) >= _MAX_AT_ONCE:
                fresh[path] = before
            else:
                settled.append(path)
        for path in settled:
            self._report(path, files.get(path))
        memory.save({path: files.get(path) for path in settled})
        self._fresh = fresh
        if fresh:
            return SETTLE_SECONDS
        if self.every is not None:
            return self.every or None
        return SHARED_SECONDS if is_shared(self._root) else None

    def _report(self, path: str, stamp: Stamp | None) -> None:
        full = os.path.join(self._root, path)
        about: dict[str, Any] = {"path": full, "name": os.path.basename(path)}
        if stamp is None:
            del self._known[path]
            self.emit("removed", **about)
        else:
            event = "changed" if path in self._known else "added"
            self._known[path] = stamp
            self.emit(event, **about, size=stamp[1])


class _Memory(Storage):
    """Remembers the files while the server is not running."""

    what = "the list of files"
    TABLES = """
        CREATE TABLE plan (text TEXT NOT NULL);
        CREATE TABLE files (path TEXT PRIMARY KEY, time INTEGER NOT NULL, size INTEGER NOT NULL)
            WITHOUT ROWID
    """

    def load(self, plan: str) -> dict[str, Stamp] | None:
        """The files that were there the last time. None if it was about others."""

        def action(db: sqlite3.Connection) -> dict[str, Stamp] | None:
            if db.execute("SELECT text FROM plan").fetchone() != (plan,):
                return None
            rows = db.execute("SELECT path, time, size FROM files")
            return {path: (when, size) for path, when, size in rows}

        return self._run(action, write=False)

    def start(self, plan: str, files: dict[str, Stamp]) -> None:
        def action(db: sqlite3.Connection) -> None:
            db.execute("DELETE FROM plan")
            db.execute("DELETE FROM files")
            db.execute("INSERT INTO plan VALUES (?)", (plan,))
            _insert(db, files.items())

        self._run(action, write=True)

    def save(self, files: dict[str, Stamp | None]) -> None:
        if not files:
            return

        def action(db: sqlite3.Connection) -> None:
            gone = [(path,) for path, stamp in files.items() if stamp is None]
            db.executemany("DELETE FROM files WHERE path = ?", gone)
            _insert(db, [(path, stamp) for path, stamp in files.items() if stamp is not None])

        self._run(action, write=True)


def _is_text(name: str) -> bool:
    """Linux allows names that are no texts. An event cannot tell anybody about them."""
    try:
        name.encode()
    except UnicodeEncodeError:
        return False
    return True


def _insert(db: sqlite3.Connection, files: Iterable[tuple[str, Stamp]]) -> None:
    rows = ((path, when, size) for path, (when, size) in files)
    db.executemany("INSERT OR REPLACE INTO files VALUES (?, ?, ?)", rows)
