"""Finding definitions in the files of a directory.

Every file is a source of its own, and so is every subdirectory that is a
Python package. Files that start with an underscore define nothing, but others
may use them; if one of them changes, everything is loaded again.

Looking for changes costs one ``stat`` call per file. What a file defines is
remembered in the registry together with a fingerprint of the content, so that
starting a server does not have to run plugins just to learn what they offer.
"""

from __future__ import annotations

import os
import stat
import time
from binascii import crc32

from .. import __version__
from ..device.paths import expand_path
from ..errors import HallwayError, Unavailable

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator
    from typing import Any

    from .registry import Entry, Registry

    Loader = Callable[[str, str], tuple[Iterable[Entry], dict[str, Any]]]
    #: Per file: relative name, size, time of change, inode.
    Stamp = tuple[tuple[str, int, int, int], ...]

MAX_FILES = 200
MAX_FILE_BYTES = 1024 * 1024
#: Looking for changes may take at most this part of the time.
MAX_SHARE = 0.1
#: When to try again after an error that has nothing to do with the file.
RETRY_SECONDS = 5.0


class Folder:
    """A directory whose files define tools, resources or prompts.

    ``load(path, fingerprint)`` returns the entries of one file or package and
    a dict of facts to store along with them. The fingerprint identifies this
    version of the file. ``load`` may raise anything; the error is reported and
    the previous version stays in use.
    """

    def __init__(self, path: str, load: Loader, *, suffix: str = ".py", priority: int = 10) -> None:
        self.path = os.path.abspath(expand_path(path))
        self.load = load
        self.suffix = suffix
        self.priority = priority
        self._stamps: dict[str, Stamp] = {}
        self._next_check = 0.0
        self._try_again: dict[str, float] = {}

    def __repr__(self) -> str:
        return f"<{type(self).__name__} {self.path}/*{self.suffix}>"

    # -- for classes that do more than reading files ---------------------

    def start(self, registry: Registry) -> None:
        """Called when the server starts, before the first check."""

    def stop(self) -> None:
        """Called when the server stops."""

    def bind(self, path: str, fingerprint: str, info: dict[str, Any], entries: list[Entry]) -> None:
        """Set the ``target`` of entries that the registry remembered.

        They were not loaded, because the file is still the same.
        """

    # -- looking for changes ---------------------------------------------

    def check(self, registry: Registry, *, force: bool = False) -> None:
        """Bring the registry up to date with the files.

        Does nothing if the last check was too short ago, unless ``force`` is
        set.
        """
        started = time.monotonic()
        if started < self._next_check and not force:
            return
        shared = self._stamp(*self._shared())
        found = {path: shared + self._stamp(path) for path in self.units()}
        finished = time.monotonic()
        self._next_check = finished + (finished - started) / MAX_SHARE
        for path in self._stamps.keys() - found.keys():
            registry.withdraw(path)
        previous, self._stamps = self._stamps, found
        for path, stamp in found.items():
            if previous.get(path) != stamp or self._try_again.get(path, finished) < finished:
                self._try_again.pop(path, None)
                self._update(registry, path)

    def forget(self) -> None:
        """Look at every file again, also at those that could not be loaded."""
        self._stamps.clear()
        self._try_again.clear()
        self._next_check = 0.0

    def _update(self, registry: Registry, path: str) -> None:
        try:
            fingerprint = self.fingerprint(path)
            known = registry.source(path)
            if known is not None and known.fingerprint == fingerprint:
                known.error = None  # touched, or changed back to the good version
                return
            if registry.restore(
                path,
                fingerprint,
                priority=self.priority,
                bind=lambda info, entries: self.bind(path, fingerprint, info, entries),
            ):
                return
            entries, info = self.load(path, fingerprint)
            registry.publish(
                path, entries, fingerprint=fingerprint, info=info, priority=self.priority
            )
        except Exception as exc:
            text = str(exc)
            if isinstance(exc, Unavailable):
                self._try_again[path] = time.monotonic() + RETRY_SECONDS
            elif not isinstance(exc, HallwayError) or not text:
                name = type(exc).__name__
                text = f"{name}: {text}" if text else name
            registry.report_failure(path, text)

    # -- files -----------------------------------------------------------

    def units(self) -> list[str]:
        """The files and packages that may define something."""
        units = []
        for entry in _scan(self.path):
            if entry.name.startswith((".", "_")):
                continue
            if entry.is_dir():
                if os.path.isfile(os.path.join(entry.path, "__init__" + self.suffix)):
                    units.append(entry.path)
            elif entry.name.endswith(self.suffix):
                units.append(entry.path)
        return sorted(units)

    def _shared(self) -> list[str]:
        """The files that others may use."""
        return [
            entry.path
            for entry in _scan(self.path)
            if entry.name.startswith("_") and entry.name.endswith(self.suffix)
        ]

    def _files(self, *paths: str) -> Iterator[tuple[str, os.stat_result]]:
        """The files that belong to a unit, with their status."""
        pending = list(paths)
        count = 0
        while pending:
            path = pending.pop()
            try:
                status = os.stat(path)
            except OSError:
                continue  # it vanished just now
            if stat.S_ISDIR(status.st_mode):
                pending += [
                    entry.path
                    for entry in _scan(path)
                    if not entry.name.startswith(".") and entry.name != "__pycache__"
                ]
            elif stat.S_ISREG(status.st_mode):
                yield path, status
                count += 1
                if count > MAX_FILES:
                    return  # reported by fingerprint()

    def _stamp(self, *paths: str) -> Stamp:
        return tuple(
            (path, status.st_size, status.st_mtime_ns, status.st_ino)
            for path, status in self._files(*paths)
        )

    def fingerprint(self, unit: str) -> str:
        """Identifies the content of a file or package.

        Includes the version of this program and the files it may use.
        """
        checksum = crc32(__version__.encode())
        size = 0
        files = sorted(self._files(unit, *self._shared()))
        if len(files) > MAX_FILES:
            raise ValueError(f"has more than {MAX_FILES} files")
        for path, status in files:
            if status.st_size > MAX_FILE_BYTES:
                raise ValueError(f"{os.path.basename(path)} is too large for a plugin")
            with open(path, "rb") as file:
                content = file.read()
            name = os.path.relpath(path, unit)
            checksum = crc32(content, crc32(f"{name}\0{len(content)}\0".encode(), checksum))
            size += len(content)
        return f"{checksum:08x}-{size}"

    def directories(self) -> list[str]:
        """All directories in which a change matters."""
        # If there is no folder yet, it would appear in the one above it.
        found = [self.path if os.path.isdir(self.path) else os.path.dirname(self.path)]
        for unit in self.units():
            pending = [unit] if os.path.isdir(unit) else []
            while pending and len(found) < MAX_FILES:
                path = pending.pop()
                found.append(path)
                pending += [
                    entry.path
                    for entry in _scan(path)
                    if entry.is_dir() and not entry.name.startswith((".", "__pycache__"))
                ]
        return found


def _scan(path: str) -> list[os.DirEntry[str]]:
    try:
        with os.scandir(path) as entries:
            return sorted(entries, key=lambda entry: entry.name)
    except OSError:  # it does not exist (yet), or is not readable
        return []
