"""Finding files by words in their names and in their text.

People and small models ask in sentences: "the note about the dentist". So a
file need not contain all words. Rare words count more than common ones, many
occurrences more than few, and a short text more than a long one that contains
everything (this is the usual formula BM25).

There is no index. Reading a few thousand notes takes a second or two, while
an index would have to be kept up to date all the time.
"""

from __future__ import annotations

import re
import time
from math import log

from ..errors import ToolError
from ..kit import mime
from ..kit.reply import Reply
from ..kit.text import fit, fold
from . import files

TYPE_CHECKING = False
if TYPE_CHECKING:
    from ..kit.context import Context
    from .files import SharedFolder

MAX_RESULTS = 15
#: Lines that are shown from each file, and the length of one.
MAX_LINES = 3
MAX_LINE_CHARS = 160
#: If only one file fits and it is not longer than this, all of it is shown.
#: Small models often take a search for the answer and do not read the file.
MAX_WHOLE_CHARS = 1500
#: Larger files are not read, but still found by their names.
MAX_BYTES = 1_000_000
SECONDS = 8.0
#: Results that are much worse than the best one are left out.
_MIN_SHARE = 0.35
#: A word in the name of a file says more than many in its text.
_NAME_WEIGHT = 2.5
#: The constants of BM25: how much repetition and length matter.
_K1, _B = 1.2, 0.75
#: The length of a usual note. The real average would depend on a few huge files.
_USUAL_LENGTH = 2000


class _Found:
    """A file with at least one of the words."""

    __slots__ = ("changed", "counts", "folder", "in_name", "length", "path", "score")

    def __init__(
        self,
        folder: SharedFolder,
        path: str,
        changed: float,
        counts: list[int],
        in_name: list[bool],
        length: int,
    ) -> None:
        self.folder = folder
        self.path = path
        self.changed = changed
        self.counts = counts
        self.in_name = in_name
        self.length = length
        self.score = 0.0


def split(text: str) -> list[str]:
    """The words to search for."""
    words = []
    for part in re.split(r"[\s,;:!?\"'()\[\]{}/\\]+", fold(text)):
        word = part.strip(".")
        # Whoever looks for lists also wants to find a list.
        word = word[:-1] if len(word) > 3 and word.endswith("s") else word
        if word and word not in words:
            words.append(word)
    # "at" and "my" are in every other word. But "12" may be what matters.
    return [
        word for word in words if len(word) > 2 or not word.isascii() or word.isdigit()
    ] or words


def search(places: list[tuple[SharedFolder, str]], text: str, ctx: Context, room: int) -> str:
    """Search some folders and describe the best results."""
    words = split(text)
    if not words:
        raise ToolError("The search needs at least one word")
    started = time.monotonic()
    found: list[_Found] = []
    count = 0
    note = ""
    for folder, path in places:
        for full, status in folder.walk(path=path):
            count += 1
            if count % 50 == 0:
                ctx.progress(count, message=f"{count} files searched")
                if count > files.MAX_WALKED or time.monotonic() - started > SECONDS:
                    note = f"[Only the first {count} files were searched.]"
                    break
            name = _joined(fold(files.readable(folder.relative(full))))
            in_name = [_joined(word) in name for word in words]
            counts, length = _count(full, status.st_size, words)
            if any(counts) or any(in_name):
                found.append(_Found(folder, full, status.st_mtime, counts, in_name, length))
        if note:
            break
    if not found:
        text = "\n".join(filter(None, [f"No file contains {' or '.join(words)}.", note]))
        return Reply(text, data=[])
    weights = _weigh(found, count, words)
    found.sort(key=lambda file: (-file.score, -file.changed))
    good = [file for file in found if file.score >= found[0].score * _MIN_SHARE]
    shown = good[:MAX_RESULTS]
    blocks = [_describe(file, words, weights) for file in shown]
    blocks += [""] * (len(good) - len(blocks))  # so that they are counted
    best = found[0]
    has_all = all(map(max, best.counts, best.in_name))
    heading = "" if has_all else "No file contains all of these words. The closest:"
    lines = [[line.partition(": ")[2] for line in block.split("\n")[1:]] for block in blocks]
    if len(good) == 1 and 0 < best.length <= MAX_WHOLE_CHARS:
        whole = (_read(best.path) or "").strip()
        blocks = [f"{blocks[0].splitlines()[0]}\nAll of its text:\n{whole}"]
    results = fit(blocks, MAX_RESULTS, room, "more. Use more words to find fewer.")
    data = [
        {**facts, "lines": lines[index]}
        for index, file in enumerate(shown)
        if (facts := files.facts(file.folder, file.path)) is not None
    ]
    return Reply("\n".join(filter(None, [heading, results, note])), data=data)


def _joined(text: str) -> str:
    """The same for "to-do list", "todo_list" and "To Do List"."""
    return text.replace("-", "").replace("_", "").replace(" ", "")


def _occurrences(text: str, words: list[str]) -> list[int]:
    """How often a folded text contains each word, however it uses hyphens."""
    found = []
    joined = None
    for word in words:
        count = text.count(word)
        if "-" in word.strip("-"):  # "to-do" is also "todo" and "to do"
            count += text.count(word.replace("-", "")) + text.count(word.replace("-", " "))
        elif not count and "-" in text:  # and "wifi" is also "Wi-Fi"
            joined = text.replace("-", "") if joined is None else joined
            count = joined.count(word)
        found.append(count)
    return found


def _count(path: str, size: int, words: list[str]) -> tuple[list[int], int]:
    """How often a file contains each word, and how long its text is."""
    nothing = [0] * len(words)
    kind = mime.by_name(path)
    if size == 0 or size > MAX_BYTES or (kind is not None and not mime.is_text(kind)):
        return nothing, 0
    try:
        with open(path, "rb") as file:
            data = file.read(MAX_BYTES)
    except OSError:
        return nothing, 0
    if data.isascii() and b"\0" not in data:
        # Much faster than the general way, and most files are like this.
        text: str | None = data.lower().decode("ascii")
    else:
        text = mime.decode(data)
        text = None if text is None else fold(text)
    return (nothing, 0) if text is None else (_occurrences(text, words), len(text))


def _weigh(found: list[_Found], total: int, words: list[str]) -> list[float]:
    """Give every file its score. Returns how much each word is worth."""
    weights = []
    for index in range(len(words)):
        having = sum(1 for file in found if file.counts[index] or file.in_name[index])
        weights.append(log(1 + (total - having + 0.5) / (having + 0.5)) if having else 0.0)
    for file in found:
        share = file.length / _USUAL_LENGTH
        for weight, number, in_name in zip(weights, file.counts, file.in_name, strict=True):
            if number:
                file.score += weight * number * (_K1 + 1) / (number + _K1 * (1 - _B + _B * share))
            if in_name:
                file.score += weight * _NAME_WEIGHT
    return weights


def _describe(file: _Found, words: list[str], weights: list[float]) -> str:
    """The name of a file and the lines that fit best."""
    day = time.strftime("%Y-%m-%d", time.localtime(file.changed))
    lines = [f"{file.folder.label(file.path)}  ({day})"]
    text = _read(file.path) if any(file.counts) else None
    ranked = []
    for number, line in enumerate((text or "").splitlines(), 1):
        folded = fold(line)
        counts = _occurrences(folded, words)
        score = sum(weight for count, weight in zip(counts, weights, strict=True) if count)
        if score:
            ranked.append((-score, number, line, folded))
    ranked.sort()
    for _, number, line, folded in sorted(ranked[:MAX_LINES], key=lambda item: item[1]):
        lines.append(f"  {number}: {_cut(line, folded, words)}")
    return "\n".join(lines)


def _read(path: str) -> str | None:
    try:
        with open(path, "rb") as file:
            return mime.decode(file.read(MAX_BYTES))
    except OSError:
        return None


def _cut(line: str, folded: str, words: list[str]) -> str:
    """The part of a long line that contains the first word."""
    line = line.strip()
    if len(line) <= MAX_LINE_CHARS:
        return line
    # Folding hardly ever changes the length, so this is precise enough.
    first = min((at for word in words if (at := folded.find(word)) >= 0), default=0)
    start = max(0, min(first - MAX_LINE_CHARS // 3, len(line) - MAX_LINE_CHARS))
    end = start + MAX_LINE_CHARS
    return ("…" if start else "") + line[start:end] + ("…" if end < len(line) else "")


def newest(places: list[tuple[SharedFolder, str]], count: int, room: int, ctx: Context) -> str:
    """The files that changed last."""
    found = []
    for folder, path in places:
        for full, status in folder.walk(path=path):
            found.append((status.st_mtime, full, folder))
            if len(found) >= files.MAX_WALKED:
                break
    found.sort(key=lambda file: file[:2], reverse=True)
    if ctx.wants_data:
        count, room = files.MAX_LISTED, 1 << 30  # a prompt shortens it by itself
    data = [
        facts
        for _, full, folder in found[:count]
        if (facts := files.facts(folder, full)) is not None
    ]
    lines = [f"{f['path']}  {files.size_text(f['size'])}  {f['changed']}" for f in data]
    lines += [""] * (len(found) - len(lines))
    return Reply(fit(lines, count, room, "older files.") or "[nothing]", data=data)
