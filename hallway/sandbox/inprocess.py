"""Running plugins without processes of their own, where that is impossible.

Apps on iOS must not start other programs, and neither must some apps on
Android. Plugins then run in threads of the server. What they have not declared
in ``NEEDS`` is still refused, and a call that takes too long is interrupted
between two steps of Python. But the server cannot limit their memory, cannot
stop a call that hangs in a system function, and does not survive a crash.
"""

from __future__ import annotations

import os
import sys
import threading
import time

from .. import log
from ..errors import ControlFlow, HallwayError, RpcError, ToolError
from ..kit.context import Context, ContextLink
from ..kit.failure import duration, explain, trace
from ..kit.inline import RequestLink, run_with_limit
from ..kit.item import collect, describe
from ..kit.loader import load_module, module_name
from .guard import Guard, code_folders, refusal_in
from .needs import Needs
from .process import GRACE_SECONDS, Failed

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable
    from typing import Any, TypeVar

    from ..kit.item import Item
    from ..server.context import RequestContext

    Result = TypeVar("Result")

_log = log.get("plugin")

#: How many calls of one plugin may hang before it is not used any more.
_MAX_HANGING = 3
_hanging: dict[str, list[threading.Thread]] = {}

#: The guard for the plugin that a thread works for.
_active = threading.local()
_hook_lock = threading.Lock()
_hook_is_set = False


class Interrupted(ControlFlow):
    """Raised inside a plugin that has run out of time."""


class _Link(RequestLink):
    """What the server does for a plugin is not bound by what the plugin may do."""

    #: The guard belongs to the thread, so the plugin has to stay in it.
    finish = ContextLink.finish

    def _wait_for_others(self) -> None:
        self._continue()  # its event loop is in this thread, too, and nobody else needs it

    def ask(self, requests: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
        with _Unguarded():
            return super().ask(requests)

    def use(self, kind: str, key: str, arguments: dict[str, Any]) -> dict[str, Any]:
        with _Unguarded():
            return super().use(kind, key, arguments)


class _Unguarded:
    """Takes the guard away from this thread for a moment."""

    def __enter__(self) -> None:
        self._guard = getattr(_active, "guard", None)
        _active.guard = None

    def __exit__(self, *_: object) -> None:
        _active.guard = self._guard


class InProcess:
    """Looks like a :class:`~hallway.sandbox.process.Process`, but is none."""

    pid = 0

    def __init__(self, label: str) -> None:
        self.label = label
        self.plugin: Any = None
        self.idle_since = 0.0
        self.spent = False
        self._items: dict[tuple[str, str], Item] = {}
        self._data_dir = ""

    def start(
        self, setup: dict[str, Any], environment: dict[str, str], directory: str
    ) -> dict[str, Any]:
        path = setup["path"]
        folder = os.path.dirname(path)
        self._path = path
        waiting = [thread for thread in _hanging.get(path, ()) if thread.is_alive()]
        if len(waiting) >= _MAX_HANGING:
            raise Failed("earlier calls never ended; the server has to be restarted")
        self._data_dir = setup["data"]
        if folder not in sys.path:
            sys.path.append(folder)
        _forget_modules(folder)
        self._guard = Guard(
            self.label,
            Needs(setup["needs"]),
            own=self._data_dir,
            code=[*code_folders(), folder],
            report=_log.info,
        )
        _install_hook()
        link = ContextLink()
        link.deadline = time.monotonic() + setup["seconds"]
        try:
            items = self._run(lambda: collect(load_module(path, module_name(path))), link, None)
            if items is None:
                raise Failed(f"loading takes longer than {duration(setup['seconds'])}")
            described = [describe(item) for item in items] if setup["describe"] else []
        except HallwayError:
            raise
        except BaseException as exc:
            _log.debug("%s\n%s", self.label, trace(exc))
            raise Failed(str(refusal_in(exc) or explain(exc))) from None
        self._items = {(item.kind, item.key): item for item in items}
        return {"items": described, "memory_limited": False, "network_blocked": False}

    def call(self, message: dict[str, Any], request: RequestContext) -> dict[str, Any]:
        item = self._items.get((message["kind"], message["key"]))
        if item is None:
            raise ToolError(f"{message['key']} has just been removed.")
        seconds = message["seconds"]
        link = _Link(
            request,
            self.label,
            self._data_dir,
            seconds,
            harmless=message["harmless"],
            needs=self.plugin.needs,
        )
        context = Context(link)
        work = getattr(item, message["action"])
        try:
            result: dict[str, Any] | None = self._run(
                lambda: work(message["params"], context), link, request
            )
        except (ControlFlow, RpcError, ToolError):
            raise
        except BaseException as exc:
            refusal = refusal_in(exc)
            if refusal is None:
                _log.warning("%s: %s failed\n%s", self.label, message["key"], trace(exc))
            raise ToolError(str(refusal or explain(exc))) from None
        if result is None:
            raise ToolError(f"{message['key']} took longer than {duration(seconds)}.")
        return result

    def _run(
        self, work: Callable[[], Result], link: ContextLink, request: RequestContext | None
    ) -> Result | None:
        """Do something in a thread that may only do what the plugin may."""

        def guarded() -> Result:
            _active.guard = self._guard
            try:
                return work()
            finally:
                _active.guard = None

        cancel = None if request is None else request.cancel
        return run_with_limit(guarded, link, cancel, self._interrupt)

    def _interrupt(self, thread: threading.Thread) -> None:
        """Nobody waits for the thread any more. Try to end it."""
        _raise_in(thread, Interrupted)
        thread.join(GRACE_SECONDS)
        if thread.is_alive():
            self.spent = True
            waiting = [other for other in _hanging.get(self._path, ()) if other.is_alive()]
            _hanging[self._path] = [*waiting, thread]
            _log.warning("%s: a call hangs and cannot be stopped", self.label)

    @property
    def usable(self) -> bool:
        return not self.spent

    def kill(self) -> None:
        self.spent = True

    def dismiss(self) -> None:
        self.spent = True

    def close(self, grace: float = 0.0) -> None:
        self.spent = True
        self._items = {}


def _install_hook() -> None:
    """Python cannot remove an audit hook again, so there is one for all."""
    global _hook_is_set

    with _hook_lock:
        if not _hook_is_set:
            sys.addaudithook(_check)
            _hook_is_set = True


def _check(event: str, args: tuple[Any, ...]) -> None:
    guard = getattr(_active, "guard", None)
    if guard is not None:
        guard(event, args)


def _forget_modules(folder: str) -> None:
    """Import shared files again. They may be why the plugin is loaded again."""
    inside = os.path.join(folder, "")
    for name, module in list(sys.modules.items()):
        file = getattr(module, "__file__", None)
        if isinstance(file, str) and file.startswith(inside):
            del sys.modules[name]


def _raise_in(thread: threading.Thread, exception: type[BaseException]) -> None:
    """Raise an exception in another thread as soon as it runs Python code."""
    try:
        import ctypes

        raise_in = ctypes.pythonapi.PyThreadState_SetAsyncExc
        raise_in(ctypes.c_ulong(thread.ident or 0), ctypes.py_object(exception))
    except (ImportError, AttributeError):
        pass  # then it runs until it ends by itself
