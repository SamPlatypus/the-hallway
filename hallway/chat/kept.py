"""What the model has read about the tools, kept in a file.

After every start of llama-server, the model has to read what all the tools do
before it can answer. A phone needs a minute or more for that. llama-server can
write what a model has read into a file, if it was started with a folder for such
files, which ``hallway llama`` does. After that, it takes a moment.

The file also helps when somebody else has used the model in between, such as a
tool that lets it summarize something. There is only room for one conversation:
to keep a second one in memory, a model with 4 billion parameters needs half a
gigabyte. And it helps when the model has left the memory for a while.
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
    """The files of one server of a language model.

    ``folder`` is where it keeps them. That is ``HOME/llama``, the attribute
    ``llama`` of a :class:`~hallway.home.Home`, after ``hallway llama``. Several
    conversations can share this object, also if they begin differently.
    """

    def __init__(self, model: LocalModel, folder: str) -> None:
        self.model = model
        self._folder = folder
        #: What it has written for us into a folder that we cannot see.
        self._elsewhere: set[str] = set()
        #: How the last conversation began, and the number of its last request. Without
        #: a number, nobody knows whether others have used the model since.
        self._last: tuple[str, int | None] = ("", None)

    def recall(self, beginning: str) -> bool:
        """Before a question: let the model remember that it has read this.

        Returns whether it does. If it was the last to hear from us, and as far as
        anybody knows from nobody else, there is nothing to do.
        """
        before, task = self._last
        known = before == beginning and not self._is_asleep()
        known = known and (task is None or self.model.last_task() == task)
        known = known or self._restore(self._name(beginning))
        self._last = (beginning if known else "", None)
        return known

    def keep(self, beginning: str) -> bool:
        """Write down that it has read this, and nothing else. Returns whether that worked."""
        name = self._name(beginning)
        if not self._ask("save", name):
            return False
        self._last = (beginning, None)
        path = os.path.join(self._folder, name)
        if not os.path.exists(path):
            self._elsewhere.add(name)
            return True
        try:
            _shorten(path)
            self._forget_others(name)
        except (OSError, ValueError, struct.error):
            return True  # it has another format
        # In memory there are still the other states, and llama-server would soon
        # throw away all of them except for the first, which is in the middle.
        self._ask("restore", name)
        return True

    def note(self, beginning: str) -> None:
        """The model has just read or answered something that begins like this."""
        self._last = (beginning, self.model.last_task())

    def _is_asleep(self) -> bool:
        """Whether it has left the memory, and has forgotten everything with that."""
        try:
            return bool(self.model.about().get("asleep"))
        except ToolError:
            return False

    def _name(self, beginning: str) -> str:
        """The same text means something else to another model, or to another version."""
        import hashlib

        about = self.model.about()
        facts = "\n".join(str(about.get(name)) for name in ("name", "context", "build"))
        return hashlib.sha256(f"{facts}\n{beginning}".encode()).hexdigest()[:20] + _ENDING

    def _restore(self, name: str) -> bool:
        """Bring back what is in a file. llama-server forgets everything if there is none."""
        path = os.path.join(self._folder, name)
        if name not in self._elsewhere and not os.path.exists(path):
            return False
        return self._ask("restore", name)

    def _ask(self, action: str, name: str) -> bool:
        path = f"/slots/0?action={action}"
        try:
            answer = self.model.post(path, {"filename": name}, _SECONDS)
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
