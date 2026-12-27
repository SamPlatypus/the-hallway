"""What a model file says about itself.

The files of llama.cpp begin with facts: how the model is built, how long a text
may be, and the template that puts a conversation into the form that it knows.
Then comes a list of its parts. The parts themselves are not read here, so this
takes a moment even for gigabytes.
"""

from __future__ import annotations

import mmap
import os
import struct
from itertools import pairwise

from ..errors import ToolError

TYPE_CHECKING = False
if TYPE_CHECKING:
    from typing import Any

#: The facts, with all words that the model knows, are much shorter than this.
_MAX_FACTS = 256 << 20
_NUMBERS = {0: "B", 1: "b", 2: "H", 3: "h", 4: "I", 5: "i", 6: "f", 7: "?", 10: "Q", 11: "q"}
_NUMBERS[12] = "d"
_TEXT, _LIST = 8, 9
_ARCHITECTURE, _TEMPLATE = "general.architecture", "tokenizer.chat_template"
_ALIGNMENT = "general.alignment"
#: A table with a row for each word, and half of a small Gemma 4. A token needs one row.
_TABLE = "per_layer_token_embd.weight"
#: How many numbers a file for pictures uses for each part of a picture.
_SEEN_WIDTH = "clip.vision.projection_dim"
#: What says how much memory a conversation needs.
_MEMORY = (
    "attention.head_count",
    "attention.head_count_kv",
    "attention.key_length",
    "attention.shared_kv_layers",
    "attention.value_length",
    "block_count",
    "embedding_length",
)


class ModelFile:
    """A ``.gguf`` file. Raises :class:`ToolError` if it is something else."""

    def __init__(self, path: str) -> None:
        self.path = path
        try:
            self.size = size_of(path)
            with open(path, "rb") as file:
                facts, table = _read(file.fileno(), os.path.getsize(path))
        except (OSError, ValueError, struct.error) as exc:
            raise ToolError(f"{path} cannot be read as a language model: {exc}") from exc
        #: How many bytes can stay in the file, because hardly any of them are needed at a
        #: time. Android may take their memory whenever it likes.
        self.table_bytes = table
        #: How it is built, such as ``gemma3``.
        self.architecture = str(facts.get(_ARCHITECTURE, ""))
        #: The template for conversations. Empty if there is none.
        self.template = str(facts.get(_TEMPLATE, ""))
        #: For how many tokens there can be room. 0 if it does not say.
        self.context = int(facts.get(f"{self.architecture}.context_length", 0))
        about = {name: facts.get(f"{self.architecture}.{name}", 0) for name in _MEMORY}
        heads = about["attention.head_count"]
        size = about["attention.key_length"] or about["embedding_length"] // (heads or 1)
        both = size + (about["attention.value_length"] or size)
        layers = about["block_count"] - about["attention.shared_kv_layers"]
        #: How many bytes llama.cpp needs at most to remember a token. 0 if it is unknown.
        self.token_bytes = layers * (about["attention.head_count_kv"] or heads) * both * 2
        #: The file that lets it see pictures, if it shall. See :meth:`find_eyes`.
        self.eyes = ""
        self._width = about["embedding_length"]

    @property
    def name(self) -> str:
        return os.path.basename(self.path)

    @property
    def leaves_tools_out(self) -> bool:
        """Whether its own template says nothing about tools, but ours fits.

        That is so for Gemma 3 and its relatives, which all take turns in the
        same way. The tools would be dropped without a word.
        """
        return "<start_of_turn>" in self.template and "tools" not in self.template

    def find_eyes(self) -> str:
        """The path of a file next to it that lets it see pictures. Empty if there is none.

        llama.cpp downloads such files together with the models. There may be some for other
        models as well, which hand over what they see in another size. Of those that fit, the
        smallest is good enough, and needs the least memory.
        """
        folder = os.path.dirname(os.path.abspath(self.path))
        found = []
        for name in os.listdir(folder):
            path = os.path.join(folder, name)
            if _EYES in name.lower() and name.lower().endswith(".gguf") and self._fits(path):
                found.append((os.path.getsize(path), path))
        return min(found, default=(0, ""))[1]

    def _fits(self, path: str) -> bool:
        try:
            with open(path, "rb") as file:
                facts, _ = _read(file.fileno(), os.path.getsize(path))
        except (OSError, ValueError, struct.error):
            return False
        return bool(self._width) and facts.get(_SEEN_WIDTH) == self._width


def _read(fd: int, size: int) -> tuple[dict[str, Any], int]:
    """The facts, and how large the table is that stays in the file."""
    with mmap.mmap(fd, min(size, _MAX_FACTS), access=mmap.ACCESS_READ) as data:
        if data[:4] != b"GGUF":
            raise ValueError("it is not a GGUF file")
        number, parts, count = struct.unpack_from("<IQQ", data, 4)
        if number not in (2, 3):
            raise ValueError(f"it is in version {number} of the format")
        found: dict[str, Any] = {}
        at = 24
        for _ in range(count):
            key, at = _text(data, at)
            kind = struct.unpack_from("<I", data, at)[0]
            at += 4
            if kind == _TEXT:
                found[key], at = _text(data, at)
            elif kind == _LIST:
                at = _behind_list(data, at)
            else:
                form = f"<{_NUMBERS[kind]}" if kind in _NUMBERS else ""
                if not form:
                    if _TEMPLATE in found:
                        return found, 0  # what matters most came before it
                    raise ValueError(f"{key} has the unknown type {kind}")
                found[key] = struct.unpack_from(form, data, at)[0]
                at += struct.calcsize(form)
        try:
            return found, _table(data, at, parts, size, found.get(_ALIGNMENT) or 32)
        except (ValueError, struct.error):
            return found, 0


def _table(data: mmap.mmap, at: int, count: int, size: int, alignment: int) -> int:
    """How large the table is, from where the parts begin."""
    parts = []
    for _ in range(count):
        name, at = _text(data, at)
        at += 4 + 8 * int(struct.unpack_from("<I", data, at)[0]) + 4  # its shape and type
        parts.append((struct.unpack_from("<Q", data, at)[0], name))
        at += 8
    begin = -(-at // alignment) * alignment
    parts = sorted([*parts, (size - begin, "")])
    return sum(end - at for (at, name), (end, _) in pairwise(parts) if name == _TABLE)


def _text(data: mmap.mmap, at: int) -> tuple[str, int]:
    end = at + 8 + struct.unpack_from("<Q", data, at)[0]
    if end > len(data):
        raise ValueError("it is incomplete")
    return data[at + 8 : end].decode("utf-8", "replace"), end


def _behind_list(data: mmap.mmap, at: int) -> int:
    """Skip a list. The one with all words has hundreds of thousands of them."""
    kind: int
    count: int
    kind, count = struct.unpack_from("<IQ", data, at)
    at += 12
    if kind in _NUMBERS:
        return at + count * struct.calcsize(f"<{_NUMBERS[kind]}")
    length = struct.Struct("<Q").unpack_from
    for _ in range(count):
        at = at + 8 + length(data, at)[0] if kind == _TEXT else _behind_list(data, at)
    return at


# -- finding them ---------------------------------------------------------


#: Where people keep models. The second value says how deep the folders are.
_FOLDERS = (
    (".", 1),
    ("~/models", 4),
    ("~", 1),
    ("~/llama.cpp/models", 4),
    ("~/.cache/llama.cpp", 2),
    ("~/.cache/huggingface/hub", 6),
    ("downloads:", 2),
    ("documents:", 2),
)
#: A large model can come in several files, such as ``big-00001-of-00003.gguf``.
_FIRST, _ANY = "-00001-of-", "-of-"
#: What lets a model see.
_EYES = "mmproj"


def find_models() -> list[str]:
    """The paths of all models in the usual folders."""
    from ..device.paths import expand_path
    from ..errors import NotFound

    found: dict[str, None] = {}
    seen: set[str] = set()
    for name, depth in _FOLDERS:
        try:
            folder = os.path.abspath(expand_path(name))
        except NotFound:
            continue
        for path in _models_in(folder, depth):
            real = os.path.realpath(path)
            if real not in seen:
                seen.add(real)
                found[path] = None
    return list(found)


def size_of(path: str) -> int:
    """How many bytes a model has in all of its files."""
    size = os.path.getsize(path)
    start, _, end = path.rpartition(_FIRST)
    count = end.partition(".")[0]
    if start and count.isdecimal():
        for number in range(2, int(count) + 1):
            try:
                size += os.path.getsize(f"{start}-{number:05}{_ANY}{end}")
            except OSError:
                break  # llama-server says best what is missing
    return size


def _models_in(folder: str, depth: int) -> list[str]:
    try:
        with os.scandir(folder) as entries:
            items = sorted(entries, key=lambda entry: entry.name)
    except OSError:
        return []
    found = []
    for item in items:
        name = item.name.lower()
        try:
            if name.endswith(".gguf") and item.is_file():
                is_part = _ANY in name and _FIRST not in name
                if _EYES not in name and not is_part:
                    found.append(item.path)
            elif depth > 1 and item.is_dir(follow_symlinks=False):
                found += _models_in(item.path, depth - 1)
        except OSError:
            continue
    return found
