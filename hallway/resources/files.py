"""Folders on the phone as resources.

Every shared folder is a resource with a list of what is in it, and a template
for the files: ``file:///storage/emulated/0/Documents/{+path}``. These are the
real paths, so that a link from another program or a plugin leads to the same.

Nothing outside of the shared folders can be reached, not even over symbolic
links. Hidden files are left out, because that is where programs keep passwords.
So is what belongs to the server itself: a model that could write a plugin could
do everything.
"""

from __future__ import annotations

import errno
import os
import stat
import time

from ..device.paths import expand_path, folders_behind, name_of, why_not
from ..errors import ConfigError, NotFound, ToolError
from ..kit import mime
from ..kit.content import Embedded
from ..protocol.uri import from_path, to_path
from .resource import Resource

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator
    from typing import Any, BinaryIO

    from ..kit.context import Context

DIRECTORY = "inode/directory"
#: More files than this are not listed. They can still be read and searched.
MAX_LISTED = 1000
#: How many files a search looks at.
MAX_WALKED = 20_000
#: Photos of a phone have some megabytes. The server of a model makes them smaller.
MAX_IMAGE_BYTES = 10_000_000
#: Suggestions while somebody types have to come quickly.
_COMPLETE_SECONDS = 1.0
_MAX_LINE = 64 * 1024


class SharedFolder:
    """One folder that clients may read, and maybe change."""

    def __init__(
        self,
        path: str,
        name: str = "",
        *,
        write: bool = False,
        description: str | None = None,
        max_bytes: int = 4_000_000,
        closed: Iterable[str] = (),
    ) -> None:
        """``closed`` are files and folders that nobody can reach through this one."""
        full = os.path.abspath(expand_path(path))
        #: The real path. Android has several names for the same folder.
        self.path = os.path.realpath(folders_behind(full)[0])
        self._inside = os.path.join(self.path, "")
        belongings = [os.path.realpath(own) for own in closed]
        if any(is_inside(self.path, own) for own in belongings):
            raise ConfigError(
                f"{path} belongs to the server itself, so it cannot be shared. What is in there "
                "decides what the server does"
            )
        self._closed = [own for own in belongings if is_inside(own, self.path)]
        if write:
            try:
                os.makedirs(self.path, exist_ok=True)
            except OSError as exc:
                reason = why_not(self.path, exc)
                raise ConfigError(f"the folder {path} cannot be created. {reason}") from None
        problem = why_not(self.path)
        if problem is None and not os.path.isdir(self.path):
            problem = "It is not a folder"
        if problem is not None:
            raise ConfigError(f"the folder {path} cannot be shared. {problem}")
        self.name = (name or name_of(path) or "files").replace("/", "-")
        self.write = write
        self.description = description
        #: The most that is read of one file at once.
        self.max_bytes = max_bytes

    def __repr__(self) -> str:
        return f"<{type(self).__name__} {self.name}: {self.path}>"

    # -- paths -----------------------------------------------------------

    def contains(self, path: str) -> bool:
        """Whether an absolute path without links is in this folder."""
        return path == self.path or path.startswith(self._inside)

    def locate(self, path: str) -> str:
        """The real path of something in this folder, which need not exist."""
        full = os.path.realpath(os.path.join(self.path, path))
        if not self.contains(full):
            raise NotFound(f"{path} is not in the folder {self.name}")
        if any(part.startswith(".") for part in self.relative(full).split("/")):
            raise NotFound(f"{path} is hidden, and hidden files are not shared")
        if self._is_closed(full):
            raise NotFound(f"{path} belongs to the server itself and is not shared")
        return full

    def _is_closed(self, full: str) -> bool:
        return any(is_inside(full, own) for own in self._closed)

    def relative(self, full: str) -> str:
        return full[len(self._inside) :]

    def find(self, path: str) -> str | None:
        """The relative path of an absolute one. None if it leads elsewhere.

        Android has several names for the same folder, and does not care about
        capital letters in its shared storage.
        """
        full = os.path.realpath(path)
        if self.contains(full):
            return self.relative(full)
        try:
            own = os.stat(self.path)
        except OSError:
            return None
        inside: list[str] = []
        name = "?"
        while name:
            try:
                if os.path.samestat(os.stat(full), own):
                    return "/".join(reversed(inside))
            except OSError:
                pass  # it need not exist
            full, name = os.path.split(full)
            inside.append(name)
        return None

    def label(self, full: str) -> str:
        """The short name of a file: that of the folder and the path inside."""
        relative = self.relative(full)
        return readable(f"{self.name}/{relative}" if relative else self.name)

    # -- content ---------------------------------------------------------

    def open(self, path: str) -> tuple[BinaryIO, os.stat_result]:
        """Open a file for reading, but nothing else, such as a device."""
        full = self.locate(path)
        try:
            # A pipe would block until somebody writes to it.
            fd = os.open(full, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC)
        except OSError as exc:
            raise explain(exc, self.label(full)) from exc
        status = os.fstat(fd)
        if not stat.S_ISREG(status.st_mode):
            os.close(fd)
            raise ToolError(f"{self.label(full)} is not a file")
        return os.fdopen(fd, "rb"), status

    def entries(self, path: str = "") -> list[tuple[str, os.stat_result]]:
        """The real paths of what is in a folder, sorted by name."""
        full = self.locate(path)
        try:
            with os.scandir(full) as scan:
                found = sorted(scan, key=lambda entry: (not _is_folder(entry), entry.name.lower()))
        except OSError as exc:
            raise explain(exc, self.label(full)) from exc
        shown = []
        for entry in found:
            if self._is_left_out(entry):
                continue
            try:
                shown.append((entry.path, entry.stat()))
            except OSError:
                continue  # a link to nothing, or it has just vanished
        return shown

    def walk(self, after: str = "", path: str = "") -> Iterator[tuple[str, os.stat_result]]:
        """All files in this folder and below, in a stable order.

        ``after`` is the relative path of a file. The walk continues there, and
        does not have to look at what comes before it.
        """
        yield from self._walk(self.locate(path), after.split("/") if after else [])

    def _walk(self, folder: str, after: list[str]) -> Iterator[tuple[str, os.stat_result]]:
        first = after[0] if after else ""
        try:
            with os.scandir(folder) as scan:
                found = sorted(scan, key=lambda entry: entry.name)
        except OSError:
            return  # some folders are closed to other apps
        for entry in found:
            if entry.name < first or self._is_left_out(entry):
                continue
            is_first = entry.name == first
            if entry.is_dir(follow_symlinks=False):
                yield from self._walk(entry.path, after[1:] if is_first else [])
            elif not (is_first and len(after) == 1):
                try:
                    status = entry.stat()
                except OSError:
                    continue
                if stat.S_ISREG(status.st_mode):
                    yield entry.path, status

    def _is_left_out(self, entry: os.DirEntry[str]) -> bool:
        """The same as in :meth:`locate`, for something that was found."""
        if entry.name.startswith("."):
            return True
        if not entry.is_symlink():
            return bool(self._closed) and self._is_closed(entry.path)
        full = os.path.realpath(entry.path)
        return not self.contains(full) or self._is_closed(full)

    # -- as resources ----------------------------------------------------

    def resources(self) -> list[Resource]:
        return [_FolderResource(self), _FileTemplate(self)]


class _FolderResource(Resource):
    """The folder itself, so that clients have something to start with."""

    abstract = True
    has_tool = True
    mime_type = DIRECTORY

    def __init__(self, folder: SharedFolder) -> None:
        self.uri = from_path(folder.path)
        self.name = folder.name
        self.description = folder.description or f"The files in {readable(folder.path)}"
        self.watch = folder.path
        self.timeout = 0  # it does not need a thread of its own
        self._folder = folder
        super().__init__()

    def read(self) -> str:
        return listing(self._folder, "")


class _FileTemplate(Resource):
    """The files in a folder."""

    abstract = True
    has_tool = True

    def __init__(self, folder: SharedFolder) -> None:
        self.uri = from_path(folder.path).rstrip("/") + "/{+path}{?start,lines}"
        self.name = f"{folder.name} file"
        self.description = (
            f"A file or folder in {folder.name}. Of a large text, start and lines select a part"
        )
        self.watch = os.path.join(folder.path, "{path}")
        self.index = list  # see enumerate()
        self.timeout = 0
        self._folder = folder
        super().__init__()

    def handle(self, params: dict[str, Any], context: Context) -> dict[str, Any]:
        # A file name may contain bytes that are not text. They are in the
        # address, but not in the value of the variable.
        path = to_path(params["uri"])
        if path is None:
            raise NotFound(f"There is no {params['uri']}")
        folder = self._folder
        wanted = params["arguments"]
        value = self.read(folder.relative(path), wanted.get("start", 1), wanted.get("lines"))
        from ..kit.content import contents

        return {"contents": contents(value, params["uri"])}

    def read(self, path: str = "", start: int = 1, lines: int | None = None) -> Embedded:
        folder = self._folder
        full = folder.locate(path)
        uri = from_path(full)
        if os.path.isdir(full):
            return Embedded(uri, listing(folder, path), DIRECTORY)
        file, status = folder.open(path)
        kind = mime.by_name(full)
        room = folder.max_bytes
        if kind is not None and kind.startswith("image/"):
            room = max(room, MAX_IMAGE_BYTES)  # it has no parts that could be read instead
        with file:
            if start > 1 or lines is not None:
                part = read_lines(file, folder.label(full), max(1, start), lines, room)
                return Embedded(uri, part.text, kind or "text/plain")
            if status.st_size > room:
                raise ToolError(
                    f"{folder.label(full)} has {size_text(status.st_size)}, which is too much at "
                    f"once. If it is text, read a part: {uri}?start=1&lines=500"
                )
            data = file.read(room)
        text_or_none = mime.decode(data) if kind is None or mime.is_text(kind) else None
        if text_or_none is not None:
            return Embedded(uri, text_or_none, kind or "text/plain")
        return Embedded(uri, data, kind or "application/octet-stream")

    def enumerate(self, params: dict[str, Any], context: Context) -> dict[str, Any]:
        """One page of the files in the folder. ``after`` is the last one before."""
        folder = self._folder
        after = params["after"]  # comes from a client, so it can be anything
        is_known = isinstance(after, list) and [type(part) for part in after] == [int, str]
        count, last = after if is_known else (0, "")
        found: list[dict[str, Any]] = []
        for full, status in folder.walk(last):
            if len(found) == params["size"] or count == MAX_LISTED:
                break
            found.append(
                {
                    "uri": from_path(full),
                    "name": folder.label(full),
                    **({"mimeType": kind} if (kind := mime.by_name(full)) else {}),
                    "size": status.st_size,
                    "annotations": {"lastModified": _moment(status.st_mtime)},
                }
            )
            count += 1
            last = folder.relative(full)
        else:
            return {"resources": found}
        return {"resources": found, "next": [count, last] if count < MAX_LISTED else None}

    def complete(self, params: dict[str, Any], context: Context) -> dict[str, Any]:
        folder = self._folder
        patience = time.monotonic() + _COMPLETE_SECONDS
        found = []
        for full, _ in folder.walk():
            found.append(readable(folder.relative(full)))
            if len(found) == MAX_WALKED or time.monotonic() > patience:
                break
        return {"values": found, "ranked": False}


# -- paths ---------------------------------------------------------------


def is_inside(path: str, folder: str) -> bool:
    """Whether a path is a folder or something in it.

    Capital letters do not matter, because they do not on Android's shared
    storage. So use this only to refuse something.
    """
    return os.path.join(path, "").lower().startswith(os.path.join(folder, "").lower())


# -- texts ---------------------------------------------------------------


def facts(folder: SharedFolder, full: str) -> dict[str, Any] | None:
    """What a prompt or another tool can use. None if it has just vanished."""
    try:
        status = os.stat(full)
    except OSError:
        return None
    return {
        "path": folder.label(full),
        "name": readable(os.path.basename(full)),
        "size": status.st_size,
        "changed": time.strftime("%Y-%m-%d %H:%M", time.localtime(status.st_mtime)),
        "is_folder": stat.S_ISDIR(status.st_mode),
    }


def listing(folder: SharedFolder, path: str) -> str:
    """What is in a folder, one line for each."""
    lines = []
    for full, status in folder.entries(path):
        name = readable(os.path.basename(full))
        if stat.S_ISDIR(status.st_mode):
            lines.append(f"{name}/")
        else:
            lines.append(f"{name}  {size_text(status.st_size)}  {_day(status.st_mtime)}")
        if len(lines) == MAX_LISTED:
            lines.append("[and more]")
            break
    return "\n".join(lines) or "[nothing]"


class Part:
    """Some lines of a text."""

    __slots__ = ("following", "is_cut", "text")

    def __init__(self, text: str, following: int | None, is_cut: bool) -> None:
        self.text = text
        #: The number of the next line, or None if there is none.
        self.following = following
        #: Whether a line was so long that its end is missing.
        self.is_cut = is_cut


def read_lines(file: BinaryIO, label: str, start: int, count: int | None, max_bytes: int) -> Part:
    """Some lines of a file, which is not read as a whole."""
    number = 1
    pieces: list[bytes] = []
    room = max_bytes
    end = None if count is None else start + count
    following: int | None = None
    is_cut = False
    while True:
        piece = file.readline(_MAX_LINE)
        if not piece:
            break
        if number >= start:
            if number == end:
                following = number
                break
            if len(piece) > room:
                following = number
                if number == start:
                    # Starting here again would lead to the same place.
                    pieces.append(piece[:room])
                    following, is_cut = number + 1, True
                break
            pieces.append(piece)
            room -= len(piece)
        if piece.endswith(b"\n"):
            number += 1
    text = mime.decode(b"".join(pieces), partial=True)
    if text is None:
        raise ToolError(f"{label} is not a text")
    if not pieces and start > 1:
        raise ToolError(f"{label} has only {number if piece else number - 1} lines")
    return Part(text, following, is_cut)


def readable(path: str) -> str:
    """A path without bytes that are not text."""
    return path.encode("utf-8", "surrogateescape").decode("utf-8", "replace")


def size_text(size: float) -> str:
    """A size the way people write it."""
    for unit in ("bytes", "KB", "MB"):
        if size < 1000:
            return f"{size:.3g} {unit}" if unit != "bytes" else f"{size:.0f} {unit}"
        size /= 1000
    return f"{size:.3g} GB"


def explain(exc: OSError, label: str) -> ToolError:
    """Why a file cannot be used, in words that lead to a solution."""
    if isinstance(exc, (FileNotFoundError, NotADirectoryError)):
        return NotFound(f"There is no {label}")
    if isinstance(exc, IsADirectoryError):
        return ToolError(f"{label} is a folder")
    if isinstance(exc, PermissionError) or exc.errno == errno.EROFS:
        path = exc.filename if isinstance(exc.filename, str) else ""
        return ToolError(f"Access to {label} is not possible. {why_not(path, exc)}")
    if exc.errno in (errno.ENOSPC, errno.EDQUOT):
        return ToolError(f"{label} cannot be written, because the storage is full")
    return ToolError(f"{label} cannot be used: {exc.strerror or exc}")


def _is_folder(entry: os.DirEntry[str]) -> bool:
    try:
        return entry.is_dir()
    except OSError:
        return False


def _day(moment: float) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(moment))


def _moment(moment: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(moment))
