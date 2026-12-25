"""The server's side of a plugin's process."""

from __future__ import annotations

import collections
import json
import os
import select
import signal
import socket
import subprocess
import sys
import threading
import time

from .. import log
from ..errors import (
    CannotAsk,
    ControlFlow,
    HallwayError,
    InputRequired,
    NoAnswer,
    NotFound,
    RequestCancelled,
    RpcError,
    ToolError,
)
from ..kit.failure import duration
from ..kit.inline import plugin_name
from ..server import inner
from ..transport.framing import LineSplitter

TYPE_CHECKING = False
if TYPE_CHECKING:
    from typing import Any

    from ..server.context import RequestContext

_log = log.get("plugin")

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_BOOT = "import sys; sys.path.append(sys.argv[1]); from hallway.sandbox.worker import main; main()"
#: What a stopped process gets to clean up before it is killed.
GRACE_SECONDS = 1.0
#: How often memory is checked, if the kernel does not limit it.
_WATCH_SECONDS = 0.25
#: A process that waits for work reads it at once.
_SEND_SECONDS = 10.0
#: What is kept of the output, to explain a crash.
_TAIL_LINES = 12
_MAX_LINES_PER_CALL = 200
#: How much memory a process may hold on to between two calls.
_MAX_GROWTH_KB = 48 << 10
_MAX_LINE_CHARS = 500

#: Environment variables a process gets. Others may hold secrets.
_ENVIRONMENT = (
    *("HOME", "PATH", "PREFIX", "LANG", "LANGUAGE", "TZ", "TERM", "USER", "LOGNAME", "SHELL"),
    *("LD_PRELOAD", "LD_LIBRARY_PATH", "EXTERNAL_STORAGE", "XDG_CONFIG_HOME"),
    *("BOOTCLASSPATH", "DEX2OATBOOTCLASSPATH", "SYSTEMSERVERCLASSPATH"),
    *("SSL_CERT_FILE", "SSL_CERT_DIR"),
)
_ENVIRONMENT_PREFIXES = ("LC_", "ANDROID_", "TERMUX_")
_NETWORK_ENVIRONMENT = ("http_proxy", "https_proxy", "all_proxy", "no_proxy")


class CannotStart(HallwayError):
    """No process could be started. ``lasting`` says that it never will."""

    def __init__(self, text: str, *, lasting: bool) -> None:
        super().__init__(text)
        self.lasting = lasting


class Failed(HallwayError):
    """The plugin cannot be loaded."""


class _Ended(Exception):
    """The process is gone."""


class _TimeUp(Exception):
    """The process did not answer in time."""


class _Unusable(Exception):
    """The process still runs, but must not be used any more."""


class Process:
    """Runs a plugin. Used by one thread at a time, except where noted."""

    def __init__(self, label: str, *, max_message: int) -> None:
        self.label = label
        #: What it runs. Set by its owner.
        self.plugin: Any = None
        self.idle_since = 0.0
        #: Whether it must not be used again.
        self.spent = False
        self._splitter = LineSplitter(max_message)
        self._inbox: collections.deque[dict[str, Any]] = collections.deque()
        self._tail: collections.deque[str] = collections.deque(maxlen=_TAIL_LINES)
        self._partial = b""
        self._lines = 0
        self._memory_limit: int | None = None  # in kB, if it has to be watched
        self._empty_kb = 0  # memory in use after loading
        self._interrupted = False
        self._is_working = False  # whether the plugin is in the middle of something
        self._current: object = None  # the call that is running
        self._call_lock = threading.Lock()
        self._closed = False
        self._close_lock = threading.Lock()

    # -- starting --------------------------------------------------------

    def start(
        self, setup: dict[str, Any], environment: dict[str, str], directory: str
    ) -> dict[str, Any]:
        """Start the process and load the plugin. Returns what it reports."""
        self._launch(environment, directory)
        self._is_working = True
        memory_kb = setup["memory_mb"] << 10
        self._memory_limit = memory_kb
        try:
            self._send(setup)
            answer = self._next(time.monotonic() + setup["seconds"])
        except _TimeUp:
            self.close(GRACE_SECONDS)
            raise Failed(f"loading takes longer than {duration(setup['seconds'])}") from None
        except _Unusable as exc:
            self.close()
            raise Failed(str(exc)) from None
        except _Ended:
            raise Failed(f"loading failed: {self._last_words()}") from None
        except BaseException:
            self.close()
            raise
        if "ready" not in answer:
            self.close()
            if answer.get("trace"):
                _log.debug("%s\n%s", self.label, answer["trace"])
            raise Failed(str(answer.get("failed", "unexpected answer")))
        ready: dict[str, Any] = answer["ready"]
        if ready["memory_limited"]:
            self._memory_limit = None
        self._empty_kb = ready["rss"]
        self._is_working = False
        return ready

    def _launch(self, environment: dict[str, str], directory: str) -> None:
        if not sys.executable:
            raise CannotStart("this Python cannot start other processes", lasting=True)
        try:
            ours, theirs = socket.socketpair()
            try:
                output, their_output = os.pipe()
            except OSError:
                ours.close()
                theirs.close()
                raise
            fd = theirs.fileno()
            try:
                self._process = subprocess.Popen(
                    [sys.executable, "-I", "-S", "-X", "utf8", "-c", _BOOT, _ROOT, str(fd)],
                    stdin=subprocess.DEVNULL,
                    stdout=their_output,
                    stderr=their_output,
                    env=environment,
                    cwd=directory,
                    pass_fds=(fd,),
                    start_new_session=True,
                )
            except BaseException:
                ours.close()
                os.close(output)
                raise
            finally:
                theirs.close()
                os.close(their_output)
        except OSError as exc:
            import errno

            # Apps on iOS must not start programs at all, and Android refuses
            # it to some apps. Anything else may be better in a moment.
            forbidden = (errno.ENOSYS, errno.ENOTSUP, errno.EACCES, errno.EPERM)
            raise CannotStart(str(exc), lasting=exc.errno in forbidden) from exc
        ours.settimeout(_SEND_SECONDS)
        self._socket = ours
        self._output = output
        os.set_blocking(output, False)
        self._poll = select.poll()
        self._poll.register(ours, select.POLLIN)
        self._poll.register(output, select.POLLIN)

    # -- calls -----------------------------------------------------------

    def call(self, message: dict[str, Any], request: RequestContext) -> dict[str, Any]:
        """Let the plugin do something and return the result.

        Raises :class:`ToolError` with an explanation if it fails, takes too
        long or crashes, and :class:`ControlFlow` if the call ends early.
        """
        seconds = message["seconds"]
        deadline = None if seconds is None else time.monotonic() + seconds
        self._lines = 0
        self._is_working = True
        self._current = current = object()
        remove = request.cancel.on_cancel(lambda: self._interrupt(current))
        try:
            self._send(message)
            while True:
                event = self._next(deadline)
                if "progress" in event:
                    done, total, text = event["progress"]
                    request.progress(done, total, text)
                elif "log" in event:
                    level, data = event["log"]
                    request.log(level, data, self.label)
                elif "updated" in event:
                    request.server.hub.resource_updated(event["updated"])
                elif "ask" in event or "use" in event:
                    waited = self._answer(event, message, request)
                    if deadline is not None:
                        deadline += waited
                else:
                    return self._finish(message, event)
        except _TimeUp:
            self.close(GRACE_SECONDS)
            raise ToolError(
                f"{message['key']} took longer than {duration(seconds)} and was stopped."
            ) from None
        except _Unusable as exc:
            self.close()
            raise ToolError(str(exc)) from None
        except _Ended:
            if self._interrupted:
                self.close(GRACE_SECONDS)
                raise RequestCancelled(request.cancel.reason or "cancelled") from None
            raise ToolError(f"{message['key']} crashed: {self._last_words()}") from None
        except (ToolError, RpcError, InputRequired):
            raise
        except BaseException:
            self.close(GRACE_SECONDS)
            raise
        finally:
            remove()
            with self._call_lock:
                self._current = None  # a cancellation that comes later has no effect
                if self._interrupted:
                    self.spent = True

    def _answer(
        self, event: dict[str, Any], message: dict[str, Any], request: RequestContext
    ) -> float:
        """Pass a question on to the client, or use something else that the server offers.

        Returns how many seconds of this do not count.
        """
        stood = request.clock.stood
        reply: dict[str, Any]
        try:
            if "ask" in event:
                reply = {"answer": request.ask_client(event["ask"])}
            else:
                kind, key, arguments = event["use"]
                self.plugin.needs.check_use(kind, key, self.label)
                harmless, by = message["harmless"], plugin_name(self.label)
                answer = inner.use(request, kind, key, arguments, harmless=harmless, by=by)
                reply = {"answer": answer}
        except NoAnswer as exc:
            reply = {"refused": exc.message}
        except ToolError as exc:
            reply = {"refused": str(exc), "absent": isinstance(exc, NotFound)}
            if isinstance(exc, CannotAsk):
                reply["missing"] = exc.capability
        except (ControlFlow, RpcError):
            # Either the client repeats the call with the answer, or there will
            # not be one. The process can be used again if it ends cleanly.
            if not self._interrupted:
                self._send({"stop": True})
                try:
                    while not self._next(time.monotonic() + GRACE_SECONDS).get("suspended"):
                        pass
                    self._is_working = False
                except (_TimeUp, _Ended, _Unusable):
                    self.close()
            raise
        waited = request.clock.stood - stood
        self._send({**reply, "waited": waited})
        return waited

    def _finish(self, message: dict[str, Any], event: dict[str, Any]) -> dict[str, Any]:
        self._is_working = False
        self._read_output()
        if event.get("replace") or event.get("rss", 0) - self._empty_kb > _MAX_GROWTH_KB:
            self.spent = True  # a fresh one is better than one that keeps so much
        if "done" in event:
            result: dict[str, Any] = event["done"]
            return result
        if "rpc" in event:
            problem = event["rpc"]
            raise RpcError(problem["code"], problem["message"], problem.get("data"))
        if event.get("trace"):
            _log.warning("%s: %s failed\n%s", self.label, message["key"], event["trace"])
        text = str(event.get("error", "It ended without a result."))
        if "missing" in event:
            raise CannotAsk(text, event["missing"])
        if "absent" in event:
            raise NotFound(text)
        raise ToolError(text)

    def _interrupt(self, call: object) -> None:
        """Make a call end that is running in another thread."""
        with self._call_lock:
            if self._current is call:
                self._interrupted = True
                try:
                    self._socket.shutdown(socket.SHUT_RD)
                except OSError:
                    pass  # it is ending anyway

    # -- messages --------------------------------------------------------

    def _send(self, message: dict[str, Any]) -> None:
        data = json.dumps(message, separators=(",", ":")).encode("ascii") + b"\n"
        try:
            self._socket.sendall(data)
        except OSError:
            raise _Ended from None

    def _next(self, deadline: float | None) -> dict[str, Any]:
        """Wait for the next message, and take care of output meanwhile."""
        while not self._inbox:
            pause = None if deadline is None else deadline - time.monotonic()
            if pause is not None and pause <= 0:
                raise _TimeUp
            if self._memory_limit is not None:
                self._check_memory(self._memory_limit)
                pause = _WATCH_SECONDS if pause is None else min(pause, _WATCH_SECONDS)
            ready = [fd for fd, _ in self._poll.poll(None if pause is None else pause * 1000 + 1)]
            if self._output in ready:
                self._read_output()
            if self._socket.fileno() in ready:
                self._receive()
        return self._inbox.popleft()

    def _receive(self) -> None:
        try:
            data = self._socket.recv(256 * 1024)
        except OSError:
            data = b""
        if not data:
            raise _Ended
        for line in self._splitter.feed(data):
            if line is None:
                raise _Unusable("The result is too large.")
            try:
                message = json.loads(line)
                assert isinstance(message, dict)
            except (ValueError, AssertionError):
                raise _Unusable("Its process sent something unexpected.") from None
            self._inbox.append(message)

    def _read_output(self) -> None:
        """Whatever the plugin prints goes to the log."""
        while True:
            try:
                data = os.read(self._output, 65536)
            except BlockingIOError:
                return
            except OSError:
                data = b""
            if not data:
                try:
                    self._poll.unregister(self._output)
                except KeyError:
                    pass
                return
            *lines, self._partial = (self._partial + data).split(b"\n")
            if len(self._partial) > _MAX_LINE_CHARS * 4:
                lines, self._partial = [*lines, self._partial], b""
            for line in lines:
                self._print(line)

    def _print(self, line: bytes) -> None:
        text = line.decode("utf-8", "replace").rstrip()[:_MAX_LINE_CHARS]
        if not text:
            return
        self._tail.append(text)
        self._lines += 1
        if self._lines <= _MAX_LINES_PER_CALL:
            _log.info("%s: %s", self.label, text)
        elif self._lines == _MAX_LINES_PER_CALL + 1:
            _log.info("%s: (more output is not shown)", self.label)

    def _check_memory(self, limit: int) -> None:
        try:
            with open(f"/proc/{self._process.pid}/statm", "rb") as file:
                pages = int(file.read().split()[1])
        except (OSError, ValueError, IndexError):
            return
        if pages * os.sysconf("SC_PAGE_SIZE") // 1024 > limit:
            raise _Unusable(f"It needs more memory than the {limit >> 10} MB it may use.")

    # -- the end ---------------------------------------------------------

    @property
    def usable(self) -> bool:
        """Whether an idle process waits for work. It should have nothing to say."""
        if self.spent:
            return False
        self._read_output()
        return not any(fd == self._socket.fileno() for fd, _ in self._poll.poll(0))

    @property
    def pid(self) -> int:
        return self._process.pid

    def kill(self) -> None:
        """End the process at once. For use from any thread."""
        with self._close_lock:
            if not self._closed:
                self.spent = True
                self._signal(signal.SIGKILL)

    def dismiss(self) -> None:
        """Ask the process to end, without waiting. :meth:`close` must follow."""
        self.spent = True
        # The end of the connection makes an idle process leave, and the signal
        # one that is busy. Its "finally" blocks still run.
        self._socket.close()
        if self._is_working:
            self._signal(signal.SIGTERM)

    def close(self, grace: float = 0.0) -> None:
        """End the process and everything it started. Safe to call twice.

        ``grace`` is how long it may take to clean up. Not while another thread
        uses the process; there is :meth:`kill` for that.
        """
        with self._close_lock:
            if self._closed:
                return
            self._closed = self.spent = True
            if grace:
                self.dismiss()
                try:
                    self._process.wait(grace)
                except subprocess.TimeoutExpired:
                    pass
            # Programs it has started may be left, even if it is gone itself.
            self._signal(signal.SIGKILL)
            self._process.wait()
            self._read_output()
            self._socket.close()
            os.close(self._output)

    def _signal(self, number: int) -> None:
        try:
            os.killpg(self._process.pid, number)
        except (ProcessLookupError, PermissionError):
            pass

    def _last_words(self) -> str:
        """Why the process ended by itself."""
        self.close()
        code = self._process.returncode
        if code == -signal.SIGKILL:
            reason = "the system ended its process, probably because memory was short"
        elif code < 0:
            try:
                name = signal.Signals(-code).name
            except ValueError:
                name = f"signal {-code}"
            reason = f"its process ended with {name}"
        else:
            reason = f"its process ended with exit code {code}"
        if self._partial:
            self._print(self._partial)
        tail = "\n".join(self._tail)
        return f"{reason}\n{tail}" if tail else reason


def environment(names: list[str], *, network: bool, directory: str) -> dict[str, str]:
    """The environment variables for a plugin."""
    wanted = {*_ENVIRONMENT, *names}
    if network:
        wanted.update(_NETWORK_ENVIRONMENT, (name.upper() for name in _NETWORK_ENVIRONMENT))
    chosen = {
        name: value
        for name, value in os.environ.items()
        if name in wanted or name.startswith(_ENVIRONMENT_PREFIXES)
    }
    chosen["TMPDIR"] = directory
    return chosen
