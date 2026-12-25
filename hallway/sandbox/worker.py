"""The process that runs one plugin.

It is started when the plugin is needed, carries out one call after the other,
and is ended when it has been idle for a while. The server kills it if a call
takes too long; the rest of the server does not notice.
"""

from __future__ import annotations

import os
import signal
import sys
import threading
import time

from ..errors import CannotAsk, ControlFlow, NotFound, RpcError, ToolError
from ..kit.context import Context, ContextLink
from ..kit.failure import explain, trace
from ..kit.item import collect, describe
from ..throttle import Throttle
from .channel import Channel, TooLarge
from .guard import Guard, block_network, code_folders, refusal_in
from .needs import Needs

TYPE_CHECKING = False
if TYPE_CHECKING:
    from asyncio import AbstractEventLoop
    from collections.abc import Mapping
    from types import FrameType
    from typing import Any

    from ..kit.item import Item

#: Average time between two progress messages. The server limits them, too.
_PROGRESS_INTERVAL = 0.05
#: The server ends calls in time. If it is gone, the kernel does, a bit later.
_LAST_RESORT_SECONDS = 10


class Suspended(ControlFlow):
    """The client has to answer a question first. It will repeat the call."""


class Stopped(ControlFlow):
    """The call was cancelled or took too long."""


def main() -> None:
    fd = int(sys.argv[2])
    os.set_inheritable(fd, False)
    signal.signal(signal.SIGTERM, _stop)
    try:
        Worker(Channel(fd)).run()
    finally:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)  # it is on its way


def _stop(_signal: int, _frame: FrameType | None) -> None:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)  # once is enough
    raise Stopped


class Worker:
    def __init__(self, channel: Channel) -> None:
        self._channel = channel
        self._items: dict[tuple[str, str], Item] = {}
        self._memory_mb = 0
        self._data_dir = ""
        #: For ``async`` functions. It lasts as long as this process, so that they can
        #: use a connection again that an earlier call has opened.
        self._loop: AbstractEventLoop | None = None

    def run(self) -> None:
        setup = self._channel.receive()
        if setup is None:
            return
        try:
            ready = self._set_up(setup)
        except Stopped:
            return
        except BaseException as exc:
            failure = self._describe_failure(exc)
            self._channel.send({"failed": failure["error"], "trace": failure.get("trace")})
            return
        self._channel.send({"ready": ready})
        try:
            while True:
                message = self._channel.receive()
                if message is None:
                    return
                self._call(message)
        except (Stopped, BrokenPipeError):
            pass
        finally:
            if self._loop is not None:
                from ..kit.coroutines import tidy_up

                tidy_up(self._loop)

    # -- starting --------------------------------------------------------

    def _set_up(self, setup: Mapping[str, Any]) -> dict[str, Any]:
        from ..kit import loader
        from . import limits

        needs = Needs(setup["needs"])
        path = setup["path"]
        self._data_dir = setup["data"]
        self._memory_mb = setup["memory_mb"]
        self._channel.limit = setup["max_result"]
        self._arm(setup["seconds"])
        for stream in (sys.stdout, sys.stderr):
            if stream is not None:
                stream.reconfigure(line_buffering=True)  # type: ignore[union-attr]
        folder = os.path.dirname(path)
        # The framework has been found. What lies next to it is of no concern.
        sys.path = [entry for entry in sys.path if entry != sys.argv[1]]
        sys.path += [entry for entry in (*setup["import"], folder) if entry not in sys.path]
        is_limited = limits.apply(
            # Android's own programs need more, and they would inherit it.
            memory=None if needs.programs else self._memory_mb << 20,
            file_size=setup["max_file"],
            cores=tuple(setup.get("cores", ())),
        )
        guard = Guard(
            os.path.basename(path),
            needs,
            own=self._data_dir,
            code=[*code_folders(), folder],
            # Standard error leads to the server's log.
            report=lambda text: print(text, file=sys.stderr),
        )
        blocked = not needs.network and block_network()
        sys.addaudithook(guard)
        module = loader.load_module(path, loader.module_name(path))
        items = collect(module)
        ready: dict[str, Any] = {"memory_limited": is_limited, "network_blocked": blocked}
        if setup["describe"]:
            ready["items"] = [describe(item) for item in items]
        self._items = {(item.kind, item.key): item for item in items}
        signal.alarm(0)
        ready["rss"] = limits.resident_kb()
        return ready

    # -- calls -----------------------------------------------------------

    def _call(self, message: dict[str, Any]) -> None:
        from .limits import resident_kb

        link = _Link(self, message)
        outcome: dict[str, Any]
        try:
            self._arm(message["seconds"])
            item = self._items.get((message["kind"], message["key"]))
            if item is None:
                raise ToolError(f"{message['key']} has just been removed.")
            work = getattr(item, message["action"])
            outcome = {"done": work(message["params"], Context(link))}
        except Suspended:
            outcome = {"suspended": True}
        except Stopped:
            raise
        except RpcError as exc:
            outcome = {"rpc": exc.to_object()}
        except BaseException as exc:
            outcome = self._describe_failure(exc)
            # What was allocated until now may be in any state.
            outcome["replace"] = isinstance(exc, (MemoryError, SystemExit))
        finally:
            signal.alarm(0)
        link.end()
        for stream in (sys.stdout, sys.stderr):
            if stream is not None:
                stream.flush()
        outcome["rss"] = resident_kb()
        try:
            self._channel.send(outcome)
        except (TypeError, ValueError, RecursionError) as exc:
            text = str(exc) if isinstance(exc, TooLarge) else f"JSON cannot express it: {exc}"
            self._channel.send({"error": text, "rss": outcome["rss"]})

    def finish(self, value: Any) -> Any:
        """What a function returned. Runs it if it is ``async``."""
        if not hasattr(value, "__await__"):
            return value
        import asyncio

        from ..kit.coroutines import dispose

        async def wait() -> Any:
            return await value

        if self._loop is None:
            self._loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self._loop)
        task = self._loop.create_task(wait())
        try:
            return self._loop.run_until_complete(task)
        finally:
            if not task.done():  # it was interrupted, and may have to tidy up
                task.cancel()
                self._loop.run_until_complete(asyncio.wait([task]))
            dispose(value)

    def _arm(self, seconds: float | None) -> None:
        """Make sure that this process ends even if the server is gone."""
        signal.alarm(0 if seconds is None else int(seconds) + _LAST_RESORT_SECONDS)

    # -- what went wrong -------------------------------------------------

    def _describe_failure(self, exc: BaseException) -> dict[str, Any]:
        """One line for a model or for the author, and the details."""
        if isinstance(exc, MemoryError):
            text = f"It needs more memory than the {self._memory_mb} MB it may use."
            return {"error": text}
        refusal = refusal_in(exc)
        if refusal is not None:
            return {"error": str(refusal)}
        if isinstance(exc, CannotAsk):
            return {"error": str(exc), "missing": exc.capability}
        if isinstance(exc, NotFound):
            return {"error": str(exc), "absent": True}
        if isinstance(exc, ToolError):
            return {"error": str(exc)}
        return {"error": explain(exc), "trace": trace(exc)}


class _Link(ContextLink):
    """Connects a :class:`Context` with the server."""

    def __init__(self, worker: Worker, message: dict[str, Any]) -> None:
        self._worker = worker
        self._channel = worker._channel
        self._seconds = message["seconds"]
        self._throttle = Throttle(_PROGRESS_INTERVAL)
        self.abilities = frozenset(message["abilities"])
        self.client = message["client"]
        self.max_text = message["max_text"]
        self.is_inner = message["inner"]
        self.data_dir = worker._data_dir
        #: One question after the other, even if several threads have some.
        self._asking = threading.Lock()
        if self._seconds is not None:
            self.deadline = time.monotonic() + self._seconds

    def finish(self, value: Any) -> Any:
        return self._worker.finish(value)

    def end(self) -> None:
        with self._asking:  # nobody else may read what the server says next
            super().end()

    def _tell(self, message: dict[str, Any]) -> None:
        if not self.ended:  # a thread may still be busy after the function has returned
            self._channel.send(message)

    def progress(self, done: float, total: float | None, message: str | None) -> None:
        if self._throttle.allows() or (total is not None and done >= total):
            self._tell({"progress": [done, total, message]})

    def log(self, level: str, data: Any) -> None:
        from ..kit.content import plain

        self._tell({"log": [level, plain(data)]})

    def updated(self, uri: str) -> None:
        self._tell({"updated": uri})

    def ask(self, requests: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
        return self._request({"ask": requests})

    def use(self, kind: str, key: str, arguments: dict[str, Any]) -> dict[str, Any]:
        return self._request({"use": [kind, key, arguments]})

    def _request(self, message: dict[str, Any]) -> dict[str, Any]:
        """Let the server do something."""
        with self._asking:
            if self.ended:
                raise Stopped
            signal.alarm(0)
            self._channel.send(message)
            reply = self._channel.receive()
            if reply is None:
                raise Stopped
            if self.deadline is not None:
                # The time that a person or a language model needs does not count.
                self.deadline += reply.get("waited", 0.0)
            self._worker._arm(self._seconds)
        if "answer" in reply:
            answer: dict[str, Any] = reply["answer"]
            return answer
        if "refused" in reply:
            text = reply["refused"]
            if "missing" in reply:
                raise CannotAsk(text, reply["missing"])
            raise NotFound(text) if reply.get("absent") else ToolError(text)
        raise Suspended
