"""What the model has read about the tools, kept in a file.

After every start of llama-server, the model has to read what all the tools do
before it can answer. A phone needs a minute or more for that. llama-server can
write what a model has read into a file, if it was started with a folder for such
files, which ``hallway llama`` does. After that, it takes a moment.

The file also helps when somebody else has used the model in between, such as a
tool that lets it summarize something. There is only room for one conversation:
to keep a second one in memory, a model with 4 billion parameters needs half a
gigabyte.
"""

from __future__ import annotations

import os
import struct

from ..errors import ToolError

TYPE_CHECKING = False
if TYPE_CHECKING:
    from ..device.model import LocalModel

#: Below this many seconds of reading, a file of some hundred megabytes is not worth it.
WORTH_SECONDS = 5.0
#: A file per set of tools and model. More would only fill the storage.
_MAX_FILES = 2
_ENDING = ".kept"
_SECONDS = 120.0
#: Behind what the model has read, llama-server writes other states that it could go
#: back to: the format (a name and a version), how many there are, and then each.
_FORMAT = b"SCKP" + struct.pack("<I", 1)
_UNFINISHED = b"SCKP" + struct.pack("<I", 0)
_HEAD = len(_FORMAT) + 4


class Kept:
    """The files of one server of a language model. ``folder`` is where it keeps them."""

    def __init__(self, model: LocalModel, folder: str) -> None:
        self._model = model
        self._folder = folder
        #: What the model can be made to remember at any time.
        self._beginning = ""
        #: The request that has used the model last, when it was one of ours.
        self._task: int | None = None

    def recall(self, beginning: str) -> bool:
        """Let the model remember that it has read this. Returns whether it does."""
        if not self._ask("restore", self._name(beginning)):
            return False
        self._beginning = beginning
        return True

    def keep(self, beginning: str) -> bool:
        """Write down that it has read this, and nothing else. Returns whether that worked."""
        name = self._name(beginning)
        if not self._ask("save", name):
            return False
        self._beginning = beginning
        path = os.path.join(self._folder, name)
        try:
            _shorten(path)
            self._forget_others(name)
        except (OSError, ValueError, struct.error):
            pass  # it is in another folder, or another format
        return True

    def note(self) -> None:
        """The model has just answered us. From now on, :meth:`recover` notices others."""
        if self._beginning:
            self._task = self._model.last_task()

    def recover(self) -> bool:
        """Before a question: if others have used the model, let it remember the beginning.

        Returns whether that was necessary. Without :meth:`note` since the last time,
        nobody knows, and the model is left alone.
        """
        before, self._task = self._task, None
        if before is None or self._model.last_task() == before:
            return False
        return self.recall(self._beginning)

    def _name(self, beginning: str) -> str:
        """The same text means something else to another model, or to another version."""
        import hashlib

        about = self._model.about()
        facts = "\n".join(str(about.get(name)) for name in ("name", "context", "build"))
        return hashlib.sha256(f"{facts}\n{beginning}".encode()).hexdigest()[:20] + _ENDING

    def _ask(self, action: str, name: str) -> bool:
        path = f"/slots/0?action={action}"
        try:
            answer = self._model.post(path, {"filename": name}, _SECONDS)
        except ToolError:
            return False  # there is no such file, or no folder for them
        return bool(answer.get("n_restored") or answer.get("n_saved"))

    def _forget_others(self, name: str) -> None:
        paths = [
            os.path.join(self._folder, each)
            for each in os.listdir(self._folder)
            if each.endswith(_ENDING) and each != name
        ]
        paths.sort(key=os.path.getmtime, reverse=True)
        for path in paths[_MAX_FILES - 1 :]:
            os.unlink(path)


def _shorten(path: str) -> None:
    """Cut off the other states, which are often larger than what matters.

    One has to stay if a model with a sliding window (Gemma 3 with 4 billion
    parameters: 1024 tokens) has read less than fits into its window. Then
    llama-server only goes on from such a state. If the file looks different
    from what is expected here, it stays as it is.
    """
    import mmap

    with open(path, "r+b") as file:
        with mmap.mmap(file.fileno(), 0) as data:
            start = data.find(_FORMAT)
            while start >= 0:
                states = _states(data, start)
                if states and states[-1][1] == len(data):
                    break
                start = data.find(_FORMAT, start + 1)
            else:
                return
            end = start
            first, behind, position = states[-1]
            if position == 0:
                # Whatever happens in between, llama-server does not use half of it.
                data[start : start + len(_FORMAT)] = _UNFINISHED
                data.move(start + _HEAD, first, behind - first)
                data[start + len(_FORMAT) : start + _HEAD] = struct.pack("<I", 1)
                data[start : start + len(_FORMAT)] = _FORMAT
                end = start + _HEAD + behind - first
        if end > 0:
            file.truncate(end)


def _states(data: object, start: int) -> list[tuple[int, int, int]]:
    """Where each state begins and ends if they are here, and the first token it knows."""
    at = start + _HEAD
    size = len(data)  # type: ignore[arg-type]
    if at > size:
        return []
    count = struct.unpack_from("<I", data, start + len(_FORMAT))[0]  # type: ignore[arg-type]
    found = []
    for _ in range(min(count, 1000)):
        begin = at
        if at + 16 > size:
            return []
        position = struct.unpack_from("<i", data, at + 8)[0]  # type: ignore[arg-type]
        at += 16  # how many tokens, and from where to where
        for _ in range(3):
            if at + 8 > size:
                return []
            at += 8 + struct.unpack_from("<Q", data, at)[0]  # type: ignore[arg-type]
        found.append((begin, at, position))
    return found
