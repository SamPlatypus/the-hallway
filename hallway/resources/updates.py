"""Noticing that files have changed that subscribed resources depend on.

Nothing is watched unless a client has asked to be told. Then the kernel
reports changes, so waiting costs no energy.
"""

from __future__ import annotations

import os
import stat
import threading
import time
from binascii import crc32

from .. import log
from ..device.paths import expand_path, is_shared
from ..errors import NotFound
from ..server.subscriptions import RESOURCES
from .checks import leads_elsewhere, texts

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Iterable
    from typing import Any

    from ..registry.registry import Entry
    from ..registry.watch import Watcher
    from ..server.core import Server
    from ..transport.reactor import Timer
    from .feature import Resources

    #: What is remembered about a file or folder in order to compare it.
    Stamp = tuple[Any, ...]

_log = log.get("resources")

#: Every watched folder costs the kernel about 1 kB.
MAX_FOLDERS = 300
MAX_FILES = 1000
#: Looking for changes may take at most this part of the time.
_MAX_SHARE = 0.1
#: On shared storage, changes by other apps may go unnoticed. So have a look.
_LOOK_SECONDS = 30.0
#: The same while energy is saved.
_SAVING_SECONDS = 300.0
#: When to try again if the server is busy.
_RETRY_SECONDS = 1.0
#: How far the times of files can lag behind the clock, in nanoseconds: by a tick of the
#: kernel, and on a memory card by two seconds.
_LAG, _SHARED_LAG = 20_000_000, 2_000_000_000


class Updates:
    """Sends ``resources/updated`` and ``list_changed`` when files change."""

    def __init__(self, resources: Resources) -> None:
        self._resources = resources
        self._server: Server | None = None
        self._lock = threading.Lock()
        self._watcher: Watcher | None = None
        #: Per address that a client has subscribed to: the paths it depends on
        #: and what they looked like the last time.
        self._known: dict[str, tuple[list[str], Stamp]] = {}
        #: The same for the folders whose content appears in the list.
        self._trees: dict[str, Stamp] = {}
        self._follows_list = False
        #: When a client has asked for something that nobody has looked at yet. What
        #: changes from then on has to be reported. In nanoseconds, 0 if there is nothing.
        self._since = 0
        #: All folders that have to be watched for this. Finding them can take
        #: a while, so it is never done on the thread for sockets.
        self._folders: list[str] = []
        self._is_shared_storage = False
        self._list_was_read = False
        self._is_running = False
        self._is_waiting = False  # whether a check will come anyway
        self._next_check = 0.0
        self._timer: Timer | None = None

    def start(self, server: Server | None) -> None:
        self._server = server
        self._is_waiting = False
        self._is_running = True
        self.interest_changed()

    def stop(self) -> None:
        with self._lock:
            self._is_running = False
            self._known = {}
            self._trees = {}
            self._folders = []
            self._follows_list = self._list_was_read = False
            watcher, self._watcher = self._watcher, None
        self._stop_watcher(watcher)

    def list_was_read(self) -> None:
        """From now on, a client may want to know when the list changes."""
        if not self._list_was_read:
            self._list_was_read = True
            self.interest_changed()

    def registry_changed(self, lists: set[str]) -> None:
        """Other resources may belong to the same addresses now."""
        if RESOURCES in lists and (self._known or self._follows_list):
            self._submit(self._follow)

    def interest_changed(self) -> None:
        """A client has started or stopped listening. Must be quick."""
        server = self._server
        if server is None or not self._is_running:
            return
        if not server.hub.wanted(RESOURCES):
            self._list_was_read = False
        wanted = server.hub.watched_uris(), self._is_list_wanted(server)
        if wanted != (set(self._known), self._follows_list):
            self._since = self._since or time.time_ns()
            self._submit(self._follow)

    def _is_list_wanted(self, server: Server) -> bool:
        """Whether to tell somebody about new and deleted files.

        Legacy clients hear about lists without asking, even if they have no
        use for them. So one of them must have read the list.
        """
        hub = server.hub
        return hub.asked_for(RESOURCES) or (self._list_was_read and hub.wanted(RESOURCES))

    def _submit(self, work: Any) -> None:
        """Do something that takes a while on another thread."""
        server = self._server
        if server is not None and self._is_running and not server.pool.submit(work):
            server.reactor.later(_RETRY_SECONDS, lambda: self._submit(work))

    # -- what to look at -------------------------------------------------

    def _follow(self) -> None:
        """Watch what clients are interested in now."""
        server = self._server
        if server is None:
            return
        unneeded = None
        updated = []
        with self._lock:
            if not self._is_running:
                return
            since, self._since = self._since, 0
            # Whatever is known has to stay. Compared with something new, the
            # changes that nobody has looked at yet would be lost.
            known = {}
            for uri in server.hub.watched_uris():
                paths = self._paths(uri)
                before = self._known.get(uri)
                if before is None or before[0] != paths:
                    before = paths, _stamp(paths)
                    # The client may have read it already, before it has changed.
                    if paths and _last_change(*before) >= since - _lag_of(paths):
                        updated.append(uri)
                known[uri] = before
            self._known = known
            self._follows_list = self._is_list_wanted(server)
            trees = self._listed_folders() if self._follows_list else []
            list_changed = any(
                _last_change_below(path) >= since - _lag_of([path])
                for path in trees
                if path not in self._trees
            )
            self._trees = {path: self._trees.get(path) or _tree_stamp(path) for path in trees}
            self._find_folders()
            if not self._folders:
                unneeded, self._watcher = self._watcher, None
            elif self._watcher is None:
                from ..registry.watch import Watcher

                self._watcher = Watcher(server.reactor, self._something_changed)
                self._watcher.start(lambda: self._folders)
            else:
                self._watcher.refresh()
            if self._watcher is not None:
                server.reactor.call(self._look_later)
        self._stop_watcher(unneeded)
        self._report(updated, list_changed)
        self.interest_changed()  # which may have happened in the meantime

    def _stop_watcher(self, watcher: Watcher | None) -> None:
        if watcher is not None and self._server is not None:
            self._server.reactor.call(self._look_later)
            watcher.stop()

    def _paths(self, uri: str) -> list[str]:
        """The files and folders that a resource depends on."""
        try:
            entry, values = self._resources.find(uri)
        except NotFound:
            return []
        for value in values.values():
            if any(leads_elsewhere(text) for text in texts(value)):
                return []
        found = []
        for pattern in entry.extra.get("watch", ()):
            path = _absolute(entry, pattern)
            for name, value in values.items():
                text = "/".join(texts(value))
                path = path.replace(f"{{{name}}}", text).replace(f"{{+{name}}}", text)
            found.append(path.rstrip("/") or "/")
        return found

    def _listed_folders(self) -> list[str]:
        """The folders whose content decides what templates stand for."""
        found = []
        for entry in self._resources.registry.entries("template"):
            if entry.extra.get("index"):
                for pattern in entry.extra.get("watch", ()):
                    folder = _absolute(entry, pattern).partition("{")[0]
                    found.append(folder if folder.endswith("/") else os.path.dirname(folder))
        return [folder.rstrip("/") or "/" for folder in dict.fromkeys(found)]

    def _find_folders(self) -> bool:
        """Find the folders in which something can happen that matters.

        Returns whether there are other ones than before.
        """
        found: dict[str, None] = {}
        for paths, _ in self._known.values():
            found.update((_nearest_folder(path), None) for path in paths)
        self._is_shared_storage = any(is_shared(path) for path in [*found, *self._trees])
        for folder in self._trees:
            for path in walk_folders(folder):
                if len(found) >= MAX_FOLDERS:
                    break
                found[path] = None
        before, self._folders = self._folders, list(found)
        return before != self._folders

    # -- looking ---------------------------------------------------------

    def _something_changed(self) -> None:
        """Compare soon, but not all the time. On the thread for sockets."""
        server = self._server
        if server is None or self._is_waiting or not self._is_running:
            return
        self._is_waiting = True
        pause = self._next_check - time.monotonic()
        if pause > 0:
            server.reactor.later(pause, lambda: self._submit(self._check))
        else:
            self._submit(self._check)

    def _look_later(self) -> None:
        """Check from time to time where the kernel does not report everything."""
        timer, self._timer = self._timer, None
        if timer is not None:
            timer.cancel()
        server = self._server
        if server is not None and self._watcher is not None and self._is_shared_storage:
            governor = server.governor
            is_saving = governor is not None and governor.saving
            pause = _SAVING_SECONDS if is_saving else _LOOK_SECONDS
            self._timer = server.reactor.later(pause, self._look)

    def _look(self) -> None:
        self._timer = None
        self._something_changed()
        self._look_later()

    def _check(self) -> None:
        server = self._server
        if server is not None and server.governor is not None:
            server.governor.look()  # this may go on for hours without any request
        started = time.monotonic()
        self._is_waiting = False  # changes from now on need another check
        updated = []
        with self._lock:
            if server is None or not self._is_running:
                return
            for uri, (paths, before) in self._known.items():
                now = _stamp(paths)
                if now != before:
                    self._known[uri] = paths, now
                    if self._paths(uri) == paths:  # its folder may not be shared any more
                        updated.append(uri)
            list_changed = False
            for folder, before in self._trees.items():
                now = _tree_stamp(folder)
                if now != before:
                    self._trees[folder] = now
                    list_changed = True
            if self._find_folders() and self._watcher is not None:
                self._watcher.refresh()
            finished = time.monotonic()
            self._next_check = finished + (finished - started) / _MAX_SHARE
        self._report(updated, list_changed)

    def _report(self, updated: list[str], list_changed: bool) -> None:
        server = self._server
        if server is not None:
            for uri in updated:
                server.hub.resource_updated(uri)
            if list_changed:
                server.hub.list_changed(RESOURCES)


def _absolute(entry: Entry, path: str) -> str:
    """The path in a ``watch`` option. Relative ones start at the own folder."""
    data_dir: str = getattr(entry.target, "data_dir", "")
    try:
        path = expand_path(path)
    except NotFound:
        pass  # there is no memory card
    return os.path.join(data_dir, path)


def _nearest_folder(path: str) -> str:
    """What to watch for a path. If it does not exist yet, it will appear there."""
    while not os.path.isdir(path) and os.path.dirname(path) != path:
        path = os.path.dirname(path)
    return path


def _stamp(paths: Iterable[str]) -> Stamp:
    """What files and folders look like. Changes whenever their content does."""
    return tuple(_look_at(path) for path in paths)


def _look_at(path: str) -> Stamp:
    try:
        status = os.stat(path)
    except OSError:
        return ()
    found = (status.st_ino, status.st_size, status.st_mtime_ns)
    if not stat.S_ISDIR(status.st_mode):
        return found
    inside = []
    for entry in _scan(path)[:MAX_FILES]:
        try:
            status = entry.stat()
        except OSError:
            continue
        inside.append((entry.name, status.st_size, status.st_mtime_ns))
    return (*found, *inside)


def _lag_of(paths: list[str]) -> int:
    return _SHARED_LAG if any(is_shared(path) for path in paths) else _LAG


def _last_change(paths: list[str], stamp: Stamp) -> int:
    """When something has changed last in what looks like this, in nanoseconds."""
    times = [0]
    for path, found in zip(paths, stamp, strict=True):
        if found:
            times += [time_ns for _, _, time_ns, *_ in (found, *found[3:])]
        else:
            times.append(_time_of(_nearest_folder(path)))  # it may have been deleted
    return max(times)


def _last_change_below(folder: str) -> int:
    """When a file has appeared or vanished last in a folder and below."""
    return max(_time_of(path) for path in walk_folders(folder))


def _time_of(path: str) -> int:
    try:
        return os.stat(path).st_mtime_ns
    except OSError:
        return 0


def _tree_stamp(folder: str) -> Stamp:
    """The names of all files in a folder and below, in short form."""
    checksum = count = 0
    for path in walk_folders(folder):
        for entry in _scan(path):
            if not entry.name.startswith("."):
                checksum = crc32(os.fsencode(entry.path), checksum)
                count += 1
                if count >= MAX_FILES:
                    return count, checksum
    return count, checksum


def walk_folders(folder: str) -> Iterable[str]:
    """A folder and those below it, without hidden ones."""
    pending = [folder]
    count = 0
    while pending and count < MAX_FOLDERS:
        path = pending.pop()
        yield path
        count += 1
        pending += [
            entry.path
            for entry in reversed(_scan(path))
            if not entry.name.startswith(".") and entry.is_dir(follow_symlinks=False)
        ]


def _scan(path: str) -> list[os.DirEntry[str]]:
    try:
        with os.scandir(path) as entries:
            return sorted(entries, key=lambda entry: entry.name)
    except OSError:
        return []
