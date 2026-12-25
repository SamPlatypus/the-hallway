"""Listening and speaking, with Termux:API."""

from __future__ import annotations

import queue
import re
import threading

from ..errors import RequestCancelled, ToolError
from ..server.cancel import CancelToken
from . import termux

TYPE_CHECKING = False
if TYPE_CHECKING:
    from typing import Any

#: How long the user may take to say something.
LISTEN_SECONDS = 60.0
#: Nobody speaks one sentence for longer.
_SPEAK_SECONDS = 120.0
#: What the dialog reports if nobody has said anything, or nothing it knows.
_NOTHING_HEARD = ("ERROR_SPEECH_TIMEOUT", "ERROR_UNKNOWN")
_NO_NETWORK = (
    "This phone wants to use the network to understand speech. In its settings for voice input, "
    "the language may be there to download. Then it works without."
)
_PROBLEMS = {
    "ERROR_NETWORK": _NO_NETWORK,
    "ERROR_NETWORK_TIMEOUT": _NO_NETWORK,
    "ERROR_INSUFFICIENT_PERMISSIONS": "Allow the app Termux:API to use the microphone first.",
}
_END_OF_SENTENCE = re.compile(r"(?<=[.!?:;])\s+|\n+")
#: Marks of Markdown: a list, where a link leads to, and everything else.
_SIGNS = re.compile(r"^[ \t]*[-+][ \t]+(?:\[ \][ \t]*)?|\]\([^()\s]*\)|[*_`#|\[\]]+", re.MULTILINE)


def is_possible() -> bool:
    return termux.program("termux-dialog") is not None


def listen(seconds: float = LISTEN_SECONDS) -> str:
    """What the user says. Empty if nothing was understood.

    There is also ``termux-speech-to-text``, but that one always expects English.
    The dialog listens for the language of the phone.
    """
    answer = termux.ask("termux-dialog", "speech", "-t", "Hallway", seconds=seconds)
    if not isinstance(answer, dict):
        return ""
    problem = str(answer.get("error") or "")
    if problem and problem not in _NOTHING_HEARD:
        raise ToolError(_PROBLEMS.get(problem) or f"The phone cannot listen: {problem}")
    return str(answer.get("text") or "").strip()


def speakable(text: str) -> str:
    """Without the signs that only matter on a screen. Empty if no word is left."""
    words = _SIGNS.sub("", text).strip()
    return words if any(sign.isalnum() for sign in words) else ""


class Speaker:
    """Reads a text aloud while it is still being written.

    ``say`` takes it in pieces of any size. Whatever is a complete sentence is
    spoken while the next one is on its way.
    """

    def __init__(self) -> None:
        self._rest = ""
        self._waiting: queue.SimpleQueue[str | None] = queue.SimpleQueue()
        self._cancel = CancelToken()
        self._problem: ToolError | None = None
        self._thread = threading.Thread(target=self._speak, name="speaker", daemon=True)
        self._thread.start()

    def say(self, text: str) -> None:
        *sentences, self._rest = _END_OF_SENTENCE.split(self._rest + text)
        for sentence in sentences:
            self._waiting.put(sentence)

    def finish(self) -> None:
        """Wait until everything is spoken. Raises ToolError if that is not possible."""
        self._waiting.put(self._rest)
        self._waiting.put(None)
        self._rest = ""
        self._thread.join()
        if self._problem is not None:
            raise self._problem

    def stop(self) -> None:
        """Be quiet."""
        self._cancel.cancel("enough")
        self._waiting.put(None)
        self._thread.join()

    def _speak(self) -> None:
        while True:
            sentence: Any = self._waiting.get()
            if sentence is None:
                return
            words = speakable(sentence)
            if not words or self._problem:
                continue
            try:
                termux.call(
                    "termux-tts-speak", text=words, seconds=_SPEAK_SECONDS, cancel=self._cancel
                )
            except RequestCancelled:
                return
            except ToolError as exc:
                self._problem = exc
