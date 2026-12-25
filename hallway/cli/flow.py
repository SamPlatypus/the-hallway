"""Text on a small screen, while it is still being written."""

from __future__ import annotations

import re

TYPE_CHECKING = False
if TYPE_CHECKING:
    from typing import IO

_BOLD, _PLAIN = "\x1b[1m", "\x1b[0m"
_PIECES = re.compile(r"(\s)")


class Flow:
    """Writes the answer of a language model piece by piece.

    A terminal breaks lines in the middle of words. On a phone, where a line has
    fifty characters, that is hard to read. So this waits for the end of each
    word and begins a new line if it does not fit. Models also like Markdown, of
    which bold text, headings and lists are shown as such.

    Without a ``width`` everything is written as it is, for files and programs. Only
    at the end there is always a new line, as in every file with text.
    """

    def __init__(self, stream: IO[str], width: int | None = None, *, styles: bool = True) -> None:
        self._stream = stream
        self._width = width
        self._styles = styles
        self._word = ""
        self._gap = ""
        self._column = 0
        self._indent = 0
        self._in_code = False
        self._bold = False
        self._heading = False
        self._is_paused = False

    def write(self, text: str) -> None:
        if self._width is None:
            self._stream.write(text)
            self._stream.flush()
            if text:
                self._column = 0 if text.endswith("\n") else 1
            return
        for piece in _PIECES.split(text):
            if piece == "\n" and self._is_paused and not self._word:
                continue  # what was shown in between separates the paragraphs already
            if piece == "\n":
                self._end_word()
                self._end_line()
            elif piece.isspace():
                self._end_word()
                self._gap += piece
            else:
                self._word += piece
        self._stream.flush()

    def pause(self) -> None:
        """Something else is shown in between, and begins on a new line."""
        if self._width is not None:
            self.finish()
            self._is_paused = True

    def finish(self) -> None:
        """The text is complete. The next thing begins on a new line."""
        self._end_word()
        if self._column:
            self._end_line()
        self._in_code = False
        self._stream.flush()

    def _end_line(self) -> None:
        if (self._bold or self._heading) and self._styles:
            self._stream.write(_PLAIN)  # nobody closes it any more
        self._stream.write("\n")
        self._gap = ""
        self._column = self._indent = 0
        self._bold = self._heading = False

    def _end_word(self) -> None:
        word, self._word = self._word, ""
        if not word:
            return
        self._is_paused = False
        assert self._width is not None
        if word.startswith("```") and not self._column:
            self._in_code = not self._in_code
        elif not self._in_code:
            if not self._column:
                word = self._begin_line(word)
                if not word:
                    return
            word = self._emphasis(word)
        gap, self._gap = self._gap, ""
        if self._heading and not self._column:
            gap = ""
        size = _columns(word)
        is_too_long = self._column + len(gap) + size > self._width
        if is_too_long and not self._in_code and self._column > self._indent:
            self._stream.write("\n" + " " * self._indent)
            self._column = self._indent
            gap = ""
        self._stream.write(gap + word)
        self._column += len(gap) + size

    def _begin_line(self, word: str) -> str:
        """The first word of a line may be a sign of Markdown."""
        if word in ("*", "-"):
            self._indent = len(self._gap) + 2
            return "•"
        if re.fullmatch(r"\d{1,2}[.)]", word):
            self._indent = len(self._gap) + len(word) + 1
        elif re.fullmatch("#{1,6}", word) and self._styles:
            self._stream.write(_BOLD)
            self._heading = True
            self._gap = ""
            return ""
        return word

    def _emphasis(self, word: str) -> str:
        if "**" not in word or not self._styles or self._heading:
            return word
        first, *others = word.split("**")
        for other in others:
            self._bold = not self._bold
            first += (_BOLD if self._bold else _PLAIN) + other
        return first


def _columns(word: str) -> int:
    """How much room a word takes. Some letters are twice as wide as others."""
    word = re.sub("\x1b\\[\\d*m", "", word)
    if word.isascii():
        return len(word)
    from unicodedata import combining, east_asian_width

    return sum(
        0 if combining(sign) else 2 if east_asian_width(sign) in "WF" else 1 for sign in word
    )
