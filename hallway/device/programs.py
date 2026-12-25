"""Runs other programs, with a time limit and without leaving anything behind."""

from __future__ import annotations

import contextlib
import os
import signal
import time

TYPE_CHECKING = False
if TYPE_CHECKING:
    import subprocess
    from collections.abc import Callable, Mapping, Sequence

    from ..server.cancel import CancelToken

#: More output than this is thrown away.
MAX_OUTPUT_BYTES = 2_000_000
#: How much of the messages is kept, from the end.
_MAX_MESSAGE_BYTES = 8_000
#: How often to look whether a program has ended that leaves its output open,
#: because it has started another one that goes on.
_LOOK_SECONDS = 0.5


class TooSlow(Exception):
    """A program was ended because its time was up."""


class Finished:
    """What has become of a program."""

    __slots__ = ("code", "is_cut", "messages", "output")

    def __init__(self, code: int, output: bytes, messages: str, is_cut: bool) -> None:
        #: What it returned, 0 if all went well.
        self.code = code
        self.output = output
        #: The end of what it wrote to its standard error.
        self.messages = messages
        #: There was more output.
        self.is_cut = is_cut

    @property
    def text(self) -> str:
        return self.output.decode("utf-8", "replace").strip()


def find(name: str, path: str | None = None) -> str | None:
    """The full path of a program, or None if there is no such program."""
    if os.path.dirname(name):
        return name if os.access(name, os.X_OK) and not os.path.isdir(name) else None
    for folder in (path or os.environ.get("PATH", "")).split(os.pathsep):
        full = os.path.join(folder, name)
        if folder and os.access(full, os.X_OK) and not os.path.isdir(full):
            return full
    return None


def end(process: subprocess.Popen[bytes], number: int = signal.SIGKILL) -> None:
    """End a program that has a session of its own, with everything that it has started."""
    if process.returncode is None:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, number)


def run(
    command: Sequence[str],
    *,
    text: str | bytes | None = None,
    seconds: float | None = None,
    cancel: CancelToken | None = None,
    cwd: str | None = None,
    env: Mapping[str, str] | None = None,
    on_line: Callable[[str], object] | None = None,
    max_bytes: int = MAX_OUTPUT_BYTES,
) -> Finished:
    """Run a program until it ends.

    ``text`` is its standard input. ``on_line`` gets every line that it writes to
    its standard error. Raises :class:`TooSlow` after ``seconds``, ``OSError`` if it
    cannot be started, and :class:`RequestCancelled` after a cancellation.
    """
    import subprocess

    limit = None if seconds is None else time.monotonic() + seconds
    process = subprocess.Popen(
        command,
        stdin=subprocess.DEVNULL if text is None else subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=cwd,
        env=env,
        bufsize=0,
        start_new_session=True,
    )
    forget = cancel.on_cancel(lambda: end(process)) if cancel is not None else None
    try:
        data = text.encode() if isinstance(text, str) else text or b""
        output, messages, is_cut = _talk(process, data, limit, on_line, max_bytes)
        try:
            process.wait(None if limit is None else max(0.0, limit - time.monotonic()))
        except subprocess.TimeoutExpired:
            raise TooSlow from None
    finally:
        if forget is not None:
            forget()
        end(process)
        process.wait()
        for pipe in (process.stdin, process.stdout, process.stderr):
            if pipe is not None:
                with contextlib.suppress(OSError):
                    pipe.close()
    if cancel is not None:
        cancel.raise_if_cancelled()
    return Finished(process.returncode, output, messages.decode("utf-8", "replace"), is_cut)


def _talk(
    process: subprocess.Popen[bytes],
    data: bytes,
    limit: float | None,
    on_line: Callable[[str], object] | None,
    max_bytes: int,
) -> tuple[bytes, bytes, bool]:
    """Write to a program and read from it, all in one thread."""
    import selectors

    assert process.stdout is not None
    assert process.stderr is not None
    output, messages, line = bytearray(), bytearray(), bytearray()
    is_cut = False
    left = memoryview(data)
    with selectors.DefaultSelector() as selector:
        for pipe in (process.stdout, process.stderr):
            os.set_blocking(pipe.fileno(), False)
            selector.register(pipe, selectors.EVENT_READ)
        if process.stdin is not None:
            os.set_blocking(process.stdin.fileno(), False)
            selector.register(process.stdin, selectors.EVENT_WRITE)
        while selector.get_map():
            pause = _LOOK_SECONDS
            if limit is not None:
                pause = min(pause, limit - time.monotonic())
                if pause <= 0:
                    raise TooSlow
            ready = selector.select(pause)
            if not ready and process.poll() is not None:
                break  # something that it has started keeps the pipes open
            for key, _ in ready:
                pipe = key.fileobj  # type: ignore[assignment]
                if pipe is process.stdin:
                    try:
                        left = left[os.write(key.fd, left[:65536]) :]
                    except BlockingIOError:
                        continue
                    except BrokenPipeError:
                        left = left[:0]  # it does not want to read all of it
                    if not left:
                        selector.unregister(pipe)
                        pipe.close()
                    continue
                try:
                    piece = os.read(key.fd, 65536)
                except BlockingIOError:
                    continue
                if not piece:
                    selector.unregister(pipe)
                elif pipe is process.stdout:
                    room = max_bytes - len(output)
                    is_cut = is_cut or len(piece) > room
                    output += piece[:room]
                else:
                    messages = (messages + piece)[-_MAX_MESSAGE_BYTES:]
                    if on_line is not None:
                        line = _report(line + piece, on_line)
    if line and on_line is not None:
        _report(line + b"\n", on_line)
    return bytes(output), bytes(messages), is_cut


def _report(text: bytearray, on_line: Callable[[str], object]) -> bytearray:
    """Pass on the complete lines. Returns the beginning of the next one."""
    *lines, rest = text.replace(b"\r", b"\n").split(b"\n")
    for line in lines:
        if line.strip():
            on_line(line.decode("utf-8", "replace").strip())
    return rest[-_MAX_MESSAGE_BYTES:]
