"""Tools for shared folders: list, read, search and write files.

Resources are for the app, which shows them to a person. A model on its own can
only call tools, and some apps know nothing else. Small models write paths in
many ways and often leave out the folder, so whatever is unambiguous is
accepted, and otherwise the answer says what would be right.
"""

from __future__ import annotations

import os
import re
import threading
import time

from ..device.paths import expand_path, is_from_app, is_place
from ..errors import ConfigError, NotFound, ToolError
from ..kit import mime
from ..kit.content import Image
from ..kit.context import Context
from ..kit.reply import Reply
from ..kit.text import fit, fold
from ..protocol.uri import from_path
from . import files
from .files import SharedFolder, explain, readable, size_text

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Iterable
    from typing import Any

    from ..tools.tool import Tool

MAX_ENTRIES = 100
#: If there are not more files, all of them are named when one is not found.
MAX_HINTS = 12
MAX_NEWEST = 30
#: What the notes around a result need, such as how to read on.
_NOTE_CHARS = 300
#: How many replaced files are kept, and how large they may be together.
MAX_KEPT = 50
MAX_KEPT_BYTES = 20_000_000


class Files:
    """All shared folders of a server, and the tools for them.

    ``keep`` is a folder for the old versions of files that a model replaces.
    ``max_text`` is how many characters the tools return at once.
    """

    def __init__(self, *, keep: str = "", max_text: int = 16_000) -> None:
        self.folders: list[SharedFolder] = []
        self.keep = keep
        self.max_text = max_text
        self._writing = threading.Lock()

    def add(self, folder: SharedFolder) -> None:
        if any(other.name.lower() == folder.name.lower() for other in self.folders):
            raise ConfigError(
                f"two shared folders are called {folder.name}; give one of them another name"
            )
        self.folders = [*self.folders, folder]

    # -- paths -----------------------------------------------------------

    def find(self, text: str) -> tuple[SharedFolder, str]:
        """What a model means by a path: the folder, and the path inside.

        Nothing has to exist there.
        """
        text = text.strip().strip("\"'`") or "."
        if text.startswith(("/", "~", "file:")) or is_place(text) or is_from_app(text):
            path = expand_path(text)
            # One shared folder may lie in another.
            for folder in sorted(self.folders, key=lambda folder: -len(folder.path)):
                inside = folder.find(path)
                if inside is not None:
                    return folder, inside
            text = text.replace(":", "/", 1) if is_place(text) else path
        is_elsewhere = os.path.isabs(text) and text.count("/") > 1
        text = os.path.normpath(text).lstrip("/") or "."
        name, _, rest = text.partition("/")
        for folder in self.folders:
            if folder.name.lower() == name.lower():
                return folder, rest
        if is_elsewhere and not any(
            os.path.exists(os.path.join(f.path, name)) for f in self.folders
        ):
            raise NotFound(f"/{name} is not shared. The path must begin with {self._names(' or ')}")
        there = [f for f in self.folders if os.path.exists(os.path.join(f.path, text))]
        if len(there) == 1 or len(self.folders) == 1:
            return (there or self.folders)[0], "" if text == "." else text
        raise NotFound(f"There is no {text}. The path must begin with {self._names(' or ')}")

    def address(self, path: str) -> str:
        """The address of a file in a shared folder, such as ``notes/todo.md``."""
        if ".." in path.split("/"):
            raise NotFound(f"There is no {path}")
        folder, inside = self.find(path)
        return from_path(os.path.join(folder.path, inside) if inside else folder.path)

    def locate(self, name: str, *, exact: bool = False) -> str:
        """The full path of a shared file, for a program that has to open it.

        With ``exact``, nobody looks for a file with a similar name.
        """
        folder, path = self.find(name) if exact else self._find_file(name)
        full = folder.locate(path)
        if exact and not os.path.exists(full):
            raise NotFound(f"There is no {folder.label(full)}")
        return full

    def _names(self, between: str = ", ") -> str:
        return between.join(folder.name for folder in self.folders)

    def _find_file(self, text: str) -> tuple[SharedFolder, str]:
        """Like :meth:`find` for a file that has to exist.

        If only one file has this name, it does not matter where it is, and not
        even that its ending is another one.
        """
        problem: ToolError
        try:
            folder, path = self.find(text)
            full = folder.locate(path)
            if os.path.exists(full):
                return folder, path
            problem = NotFound(f"There is no {folder.label(full)}")
        except NotFound as exc:
            problem = exc
        wanted = fold(os.path.basename(readable(text.strip().rstrip("/"))))
        stem = _stem(wanted)
        labels: dict[str, tuple[SharedFolder, str]] = {}
        same = []
        alike = []
        patience = time.monotonic() + 2
        for folder in self.folders:
            for full, _ in folder.walk():
                found = folder, folder.relative(full)
                labels[folder.label(full)] = found
                name = fold(readable(os.path.basename(full)))
                if wanted and wanted in (name, _stem(name)):
                    same.append(found)
                elif stem and stem == _stem(name):
                    alike.append(found)
                if len(labels) >= files.MAX_WALKED or time.monotonic() > patience:
                    break
        if len(same or alike) == 1:
            return (same or alike)[0]
        similar = [f.label(os.path.join(f.path, path)) for f, path in same[:3]]
        if not similar and wanted:
            similar = _similar(wanted, labels)
        if similar:
            raise NotFound(f"{problem}. Did you mean {' or '.join(similar)}?")
        if labels and len(labels) <= MAX_HINTS:
            raise NotFound(f"{problem}. There are only: {', '.join(labels)}")
        raise NotFound(f"{problem}. Use search_files to find it")

    # -- tools -----------------------------------------------------------

    def tools(self) -> list[Tool]:
        """The tools, with the names of the folders in their descriptions."""
        from ..tools.tool import FunctionTool

        where = f"Folders: {self._names()}."
        reading: dict[str, Any] = {"read_only": True, "open_world": False}
        found: list[Tool] = [
            FunctionTool(self.list_files, description=f"Lists files. {where}", **reading),
            FunctionTool(self.read_file, description="Reads a file.", **reading),
            FunctionTool(
                self.search_files,
                description="Finds files by words in their name or text. Use it if you do not know "
                f"where something is. {where}",
                **reading,
            ),
        ]
        writable = ", ".join(folder.name for folder in self.folders if folder.write)
        if writable:
            writing: dict[str, Any] = {"destructive": True, "open_world": False}
            # Without the second sentence, "Write an email" ends in a file.
            about = (
                "Saves a new text file, or replaces a whole one. Only for what the user wants to "
                f"keep in a file. Possible in: {writable}."
            )
            found.append(FunctionTool(self.write_file, description=about, **writing))
            found.append(FunctionTool(self.add_line, **writing))
            found.append(FunctionTool(self.change_line, **writing))
        return found

    def list_files(self, ctx: Context, folder: str = "", newest_first: bool = False) -> str | Image:
        """
        Args:
            folder: Which folder. Leave it out for an overview
            newest_first: List the files that changed last, also from the folders below
        """
        everywhere = folder.strip() in ("", "/", ".", "*") and len(self.folders) > 1
        if everywhere and not newest_first:
            lines = []
            for shared in self.folders:
                note = shared.description or ("may be changed" if shared.write else "")
                lines.append(f"{shared.name}/" + (f"  {note}" if note else ""))
            data = [files.facts(shared, shared.path) for shared in self.folders]
            return Reply("\n".join(lines), data=[each for each in data if each])
        if newest_first:
            from .search import newest

            places = [(f, "") for f in self.folders] if everywhere else [self.find(folder)]
            return newest(places, MAX_NEWEST, self._room(ctx), ctx)
        shared, path = self.find(folder)
        if os.path.isfile(shared.locate(path)):
            return self.read_file(folder, ctx)  # which is what a model means then
        if ctx.wants_data:
            entries = shared.entries(path)[: files.MAX_LISTED]
            data = [files.facts(shared, full) for full, _ in entries]
            return Reply(files.listing(shared, path), data=[each for each in data if each])
        return f"In {shared.label(shared.locate(path))}:\n{self._listing(shared, path, ctx)}"

    def _listing(self, folder: SharedFolder, path: str, ctx: Context) -> str:
        lines = files.listing(folder, path).split("\n")
        hint = "more. Use search_files to find one of them."
        return fit(lines, MAX_ENTRIES, self._room(ctx), hint)

    def _room(self, ctx: Context) -> int:
        """How many characters a result may have, without the notes around it."""
        return min(self.max_text, ctx.max_text - _NOTE_CHARS)

    def read_file(self, path: str, ctx: Context, start: int = 1) -> str | Image:
        """
        Args:
            path: Such as notes/shopping.txt
            start: The first line, to continue with a long file
        """
        folder, inside = self._find_file(path)
        full = folder.locate(inside)
        label = folder.label(full)
        if os.path.isdir(full):
            return f"{label} is a folder with these files:\n{self._listing(folder, inside, ctx)}"
        kind = mime.by_name(full)
        file, status = folder.open(inside)
        with file:
            if kind is not None and not mime.is_text(kind):
                if kind.startswith("image/") and status.st_size <= files.MAX_IMAGE_BYTES:
                    return Image(file.read(files.MAX_IMAGE_BYTES), kind)
                raise ToolError(
                    f"{label} is not a text ({kind}, {size_text(status.st_size)}), so it cannot "
                    "be read here."
                )
            part = files.read_lines(file, label, max(1, start), None, self._room(ctx))
        # Say so if the model has asked for something else.
        text = "" if label.lower().endswith(path.strip().lower()) else f"[{label}]\n"
        text += part.text or "[The file is empty.]"
        if part.is_cut:
            text += "\n[The end of this line was left out.]"
        if part.following is not None:
            text += f"\n[There is more. Continue with start={part.following}.]"
        return text

    def write_file(self, path: str, text: str, replace: bool = False) -> str:
        """
        Args:
            path: Such as notes/shopping.txt
            text: The whole text
            replace: Delete the old text of a file that exists already
        """
        with self._writing:
            folder, full = self._place(path)
            label = folder.label(full)
            if not os.path.exists(full):
                return _create(full, text, label)
            if not replace:
                raise ToolError(
                    f"{label} exists already. Use add_line to add something to it, change_line to "
                    'change something, or "replace" to delete its old text.'
                )
            data, _ = self._text_of(folder, full)
            kept = self._keep_old(full, data)
            write_text(full, text, label)
            note = f" The old text was kept in {kept}." if kept else ""
            return f"Replaced the text of {label}.{note}"

    def add_line(self, path: str, text: str) -> str:
        """Adds one or more lines at the end of a text file, such as an entry of a list.

        Args:
            path: Such as notes/shopping.txt
            text: What to add
        """
        from .change import add

        with self._writing:  # two calls at once must not lose what the other one adds
            folder, full = self._place(path, any_ending=True)
            label = folder.label(full)
            if not os.path.exists(full):
                return _create(full, text, label)
            data, old = self._text_of(folder, full)
            changed, story = add(old, text, label)
            if not changed.startswith(old.rstrip()):
                self._keep_old(full, data)
            write_text(full, changed, label)
            return story

    def change_line(self, path: str, line: str, new: str) -> str:
        """Changes, ticks off or deletes one entry of a list, or one line of a text file.

        Args:
            path: Such as notes/shopping.txt
            line: The line that shall be changed, or some words of it
            new: The whole line afterwards. "" deletes it
        """
        from .change import change

        with self._writing:
            folder, inside = self._find_file(path)
            self._must_be_writable(folder)
            full = folder.locate(inside)
            data, text = self._text_of(folder, full)
            changed, story = change(text, line, new, folder.label(full))
            self._keep_old(full, data)
            write_text(full, changed, folder.label(full))
            return story

    def _must_be_writable(self, folder: SharedFolder) -> None:
        if not folder.write:
            writable = " or ".join(other.name for other in self.folders if other.write)
            raise ToolError(f"{folder.name} may only be read. Writing is possible in {writable}.")

    def _text_of(self, folder: SharedFolder, full: str) -> tuple[bytes, str]:
        """What stands in a file that will be changed."""
        label = folder.label(full)
        file, status = folder.open(folder.relative(full))
        with file:
            if status.st_size > folder.max_bytes:
                raise ToolError(f"{label} is too large to be changed here.")
            data = file.read(folder.max_bytes)
        kind = mime.by_name(full)
        text = mime.decode(data) if kind is None or mime.is_text(kind) else None
        if text is None:
            raise ToolError(f"{label} is not a text, so it must not be changed here.")
        return data, text

    def _place(self, path: str, *, any_ending: bool = False) -> tuple[SharedFolder, str]:
        """Where to write. Nothing has to be there yet."""
        folder, inside = self.find(path)
        self._must_be_writable(folder)
        if not inside:
            raise ToolError(f"The path needs the name of a file, such as {folder.name}/new.txt")
        # What was found may be a link that leads somewhere else.
        existing = self._existing(folder.locate(inside), any_ending)
        full = folder.locate(folder.relative(existing))
        if os.path.isdir(full):
            raise ToolError(f"{folder.label(full)} is a folder. Add the name of a file.")
        return folder, full

    def _existing(self, full: str, must_exist: bool) -> str:
        """The file that a model means if it leaves out the ending.

        If it has to be there already, the ending may also be a wrong one.
        """
        folder, name = os.path.split(full)
        if os.path.exists(full) or ("." in name and not must_exist):
            return full
        try:
            found = [entry for entry in os.listdir(folder) if _stem(entry) == _stem(name)]
        except OSError:
            found = []
        if "." in name:
            return os.path.join(folder, found[0]) if len(found) == 1 else full
        # Android opens files by their ending, so one without is of little use.
        return os.path.join(folder, found[0] if len(found) == 1 else name + ".txt")

    def _keep_old(self, full: str, data: bytes) -> str:
        """Put a copy of a file away before a model replaces it."""
        if not self.keep:
            return ""
        os.makedirs(self.keep, mode=0o700, exist_ok=True)
        moment = time.strftime("%Y-%m-%d %H-%M-%S")
        path = os.path.join(self.keep, f"{moment} {os.path.basename(full)}")
        count = 1
        while os.path.exists(path):
            count += 1
            path = os.path.join(self.keep, f"{moment} ({count}) {os.path.basename(full)}")
        with open(path, "wb") as file:
            file.write(data)
        room = MAX_KEPT_BYTES
        for index, old in enumerate(sorted(os.listdir(self.keep), reverse=True)):
            old_path = os.path.join(self.keep, old)
            room -= os.path.getsize(old_path)
            if index >= MAX_KEPT or (room < 0 and index > 0):
                os.unlink(old_path)
        return path

    def search_files(self, text: str, ctx: Context, folder: str = "") -> str:
        """
        Args:
            text: One or more words
            folder: Search only here
        """
        from .search import search

        if folder.strip() in ("", "/", ".", "*"):
            places = [(shared, "") for shared in self.folders]
        else:
            places = [self.find(folder)]
        return search(places, text, ctx, self._room(ctx))


def _stem(name: str) -> str:
    """A name without its ending."""
    return name.rpartition(".")[0] or name


def _similar(wanted: str, labels: Iterable[str]) -> list[str]:
    """The files that somebody may mean who has guessed a name.

    Either it is spelled almost the same, or it has a word in common: whoever
    looks for ``trip_to_rome.txt`` would like to see ``rome.md``.
    """
    from difflib import get_close_matches

    by_name = {fold(readable(label.rpartition("/")[2])): label for label in labels}
    close = get_close_matches(wanted, by_name, n=2)
    if close:
        return [by_name[name] for name in close]
    words = set(_words(wanted))
    shared = {name: len(words.intersection(_words(name))) for name in by_name}
    best = sorted((name for name in by_name if shared[name]), key=lambda name: -shared[name])
    return [by_name[name] for name in best[:3]]


def _words(name: str) -> list[str]:
    """The words in the name of a file, without its ending."""
    stem = name.rpartition(".")[0] or name
    return [word for word in re.split(r"[\W_]+", stem) if len(word) > 2 and word != "the"]


def _create(full: str, text: str, label: str) -> str:
    os.makedirs(os.path.dirname(full), exist_ok=True)
    write_text(full, text, label)
    count = text.count("\n") + (not text.endswith("\n")) if text else 0
    return f"Created {label} with {count} line{'' if count == 1 else 's'}."


def write_text(full: str, text: str, label: str) -> None:
    """Write a file so that it always has either the old or the new content."""
    data = text.encode("utf-8", "replace")
    temporary = f"{os.path.dirname(full)}/.{os.path.basename(full)[:100]}.{os.getpid()}.new"
    try:
        try:
            _write(temporary, data)
            if os.path.exists(full):  # a program should stay one
                os.chmod(temporary, os.stat(full).st_mode & 0o777)
            os.replace(temporary, full)
        except PermissionError:
            # Android allows only pictures in the folder for pictures, not even
            # for a moment something else. So do without this precaution.
            _write(full, data)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
    except OSError as exc:
        raise explain(exc, label) from exc


def _write(path: str, data: bytes) -> None:
    with open(path, "wb") as file:
        file.write(data)
        file.flush()
        os.fsync(file.fileno())
