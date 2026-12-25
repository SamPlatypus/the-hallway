"""Running items inside the server's own process.

That is how an application offers its own functions. They are trusted and can
use everything the application has. In return, nothing protects the server from
them: a call that takes too long is answered, but its thread cannot be stopped.
"""

from __future__ import annotations

import threading

from .. import log
from ..errors import ControlFlow, NoAnswer, RequestCancelled, RpcError, ToolError
from ..registry.definitions import CHANGING
from ..registry.registry import Entry
from ..server import inner
from ..server.interact import MAY_ASK, can_ask
from .context import Context, ContextLink
from .coroutines import must_not_wait
from .failure import duration, explain, trace
from .item import items_of

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable, Iterable
    from typing import Any, TypeVar

    from ..registry.registry import Registry
    from ..sandbox.needs import Needs
    from ..server.cancel import CancelToken
    from ..server.context import RequestContext
    from .coroutines import Running
    from .item import Item

    Result = TypeVar("Result")

_log = log.get("app")

#: How many calls of one item may hang before it is not called any more.
_MAX_HANGING = 3
#: The least pause between two looks at the clock.
_LOOK_SECONDS = 0.05
#: Lists and suggestions have to come sooner than results.
SHORT_SECONDS = 10.0
#: Where there is time enough for a language model.
_MAY_THINK = MAY_ASK | {inner.HANDLE_EVENT}


def abilities(request: RequestContext) -> frozenset[str]:
    """What somebody can be asked for, and whether the server has a model."""
    if request.method not in _MAY_THINK:
        return frozenset()
    wanted = (("elicitation", "form"), ("sampling", None), ("roots", None))
    found = {name for name, mode in wanted if can_ask(request, name, mode)}
    if inner.MODEL in request.server.offers:
        found.add(inner.MODEL)
    return frozenset(found)


def plugin_name(label: str) -> str:
    """What others call a plugin: the name of its file, without the ending."""
    return label.removesuffix(".py")


def client_name(request: RequestContext) -> str:
    return str((request.client_info or {}).get("name", ""))


class RequestLink(ContextLink):
    """Connects a :class:`Context` with a request in the same process."""

    #: The ``async`` function that does the work, if it is one.
    _running: Running | None = None

    def __init__(
        self,
        request: RequestContext,
        name: str,
        data_dir: str,
        seconds: float | None,
        *,
        harmless: bool = False,
        needs: Needs | None = None,
        owner: str = "",
    ) -> None:
        """``owner`` is the connector it belongs to, if it is not the application's own."""
        self._request = request
        self._name = name
        self._owner = owner
        self._harmless = harmless
        self._needs = needs
        self.abilities = abilities(request)
        self.client = client_name(request)
        self.data_dir = data_dir
        self.deadline = None if seconds is None else self.now() + seconds
        self.max_text = request.max_text
        self.is_inner = isinstance(request, inner.InnerRequest)

    def now(self) -> float:
        return self._request.clock.now()

    def finish(self, value: Any) -> Any:
        """``async`` functions run in the loop that all of them share."""
        if not hasattr(value, "__await__"):
            return value
        self._running = running = self._request.server.coroutines.start(value)
        remove = self._request.cancel.on_cancel(running.interrupt)
        if self.ended:
            running.interrupt()
        try:
            return running.result()
        finally:
            remove()

    def end(self) -> None:
        super().end()
        if self._running is not None:
            self._running.interrupt()

    def _continue(self) -> None:
        self._request.cancel.raise_if_cancelled()
        if self.ended:
            raise RequestCancelled("the time is up")

    def _wait_for_others(self) -> None:
        """Somebody else has to do something first. That may take minutes."""
        self._continue()
        if must_not_wait():
            raise RuntimeError(
                "this would stop the event loop until there is an answer. In an async function, "
                "write: await asyncio.to_thread(ctx.ask, ...)"
            )

    def progress(self, done: float, total: float | None, message: str | None) -> None:
        self._continue()
        self._request.progress(done, total, message)

    def log(self, level: str, data: Any) -> None:
        from .content import plain

        self._continue()
        self._request.log(level, plain(data), self._name)

    def updated(self, uri: str) -> None:
        self._continue()
        self._request.server.hub.resource_updated(uri)

    def ask(self, requests: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
        self._wait_for_others()
        try:
            return self._request.ask_client(requests)
        except NoAnswer as exc:
            raise ToolError(exc.message) from None  # the tool may do without

    def use(self, kind: str, key: str, arguments: dict[str, Any]) -> dict[str, Any]:
        self._wait_for_others()
        by = self._owner or self._request.server.name
        if self._needs is not None:
            self._needs.check_use(kind, key, self._name)
            by = plugin_name(self._name)
        return inner.use(self._request, kind, key, arguments, harmless=self._harmless, by=by)


def request_of(ctx: Context) -> RequestContext:
    """The request behind a context, for parts of the framework that run in the server."""
    link = ctx._link
    assert isinstance(link, RequestLink)
    return link._request


def run_with_limit(
    work: Callable[[], Result],
    link: ContextLink,
    cancel: CancelToken | None,
    abandon: Callable[[threading.Thread], object],
) -> Result | None:
    """Do ``work`` in a thread of its own, but wait only until the deadline.

    Returns None if the time is up. ``abandon`` is then called with the thread,
    as well as after a cancellation, because nobody waits for it any more.
    """
    results: list[Result] = []
    errors: list[BaseException] = []
    done = threading.Event()

    def body() -> None:
        try:
            results.append(work())
        except BaseException as exc:
            errors.append(exc)
        finally:
            done.set()

    thread = threading.Thread(target=body, name="hallway-call", daemon=True)
    try:
        thread.start()
    except RuntimeError:  # the system is out of threads
        return work()  # without a limit, which is better than not at all
    remove = None if cancel is None else cancel.on_cancel(done.set)
    try:
        while not done.is_set():
            # The clock may stand still in the meantime, so this may need several rounds.
            left = None if link.deadline is None else link.deadline - link.now()
            if left is not None and left <= 0:
                break
            done.wait(None if left is None else max(left, _LOOK_SECONDS))
    finally:
        if remove is not None:
            remove()
    if errors:
        raise errors[0]
    if results:
        return results[0]
    link.end()
    abandon(thread)
    if cancel is not None:
        cancel.raise_if_cancelled()
    return None


class InlineTarget:
    """Carries out the calls for one item of the application."""

    __slots__ = ("_hanging", "_harmless", "_item", "_name", "_owner", "_seconds", "data_dir")

    def __init__(
        self,
        item: Item,
        *,
        data_dir: str = "",
        seconds: float | None = None,
        name: str = "",
        owner: str = "",
    ) -> None:
        """``name`` is what others call it, if that is not its own name."""
        self._item = item
        self._name = name or item.key
        self._owner = owner
        self._harmless = item.kind not in CHANGING or bool(getattr(item, "read_only", False))
        self.data_dir = data_dir
        self._seconds = item.extra().get("timeout", seconds) or None
        self._hanging: list[threading.Thread] = []

    def serve(
        self, params: dict[str, Any], request: RequestContext, action: str = "handle"
    ) -> dict[str, Any]:
        """Let the item do its work, or another ``action`` of an :class:`Item`."""
        name = self._name
        work = getattr(self._item, action)
        seconds = self._seconds
        if seconds is not None and action != "handle":
            seconds = min(seconds, SHORT_SECONDS)
        self._hanging = [thread for thread in self._hanging if thread.is_alive()]
        if len(self._hanging) >= _MAX_HANGING:
            raise ToolError(f"{name} cannot be used, because earlier calls never ended.")
        link = RequestLink(
            request, name, self.data_dir, seconds, harmless=self._harmless, owner=self._owner
        )
        context = Context(link)
        try:
            if seconds is None:
                found: dict[str, Any] = work(params, context)
                return found
            result: dict[str, Any] | None = run_with_limit(
                lambda: work(params, context), link, request.cancel, self._hanging.append
            )
        except (ControlFlow, RpcError, ToolError):
            raise
        except BaseException as exc:
            _log.warning("%s failed\n%s", name, trace(exc))
            raise ToolError(explain(exc)) from None
        if result is None:
            raise ToolError(f"{name} took longer than {duration(seconds)}.")
        return result


class Shelf:
    """What an application offers itself: one source in the registry."""

    def __init__(self, registry: Registry, group: str, *, seconds: float | None) -> None:
        self._registry = registry
        self._group = group
        self._seconds = seconds
        self._items: dict[tuple[str, str], Item] = {}
        self._targets: dict[tuple[str, str], InlineTarget] = {}
        self._lock = threading.RLock()
        self.data_dir = ""
        self._is_published = False

    def add(self, *things: Any) -> list[Item]:
        """Offer functions, items or classes. Replaces what has the same name."""
        items = []
        for thing in things:
            found = items_of(thing)
            if not found:
                raise TypeError(f"{thing!r} is neither a function nor something Hallway can use")
            items += found
        with self._lock:
            before = dict(self._items), dict(self._targets)
            for item in items:
                self._items[item.kind, item.key] = item
                self._targets.pop((item.kind, item.key), None)
            try:
                if self._is_published:
                    self.publish()
                else:
                    self._entries()  # report mistakes where they are made
            except BaseException:
                self._items, self._targets = before
                raise
        return items

    def remove(self, keys: Iterable[tuple[str, str]]) -> int:
        """Withdraw items by kind and key, all of them at once. Returns how many there were."""
        with self._lock:
            found = 0
            for key in keys:
                found += self._items.pop(key, None) is not None
                self._targets.pop(key, None)
            if found and self._is_published:
                self.publish()
            return found

    def _entries(self) -> list[Entry]:
        from ..registry import definitions

        entries = []
        for (kind, key), item in self._items.items():
            definition = definitions.check(kind, item.definition())
            target = self._targets.get((kind, key))
            if target is None:
                target = InlineTarget(item, data_dir=self.data_dir, seconds=self._seconds)
                self._targets[kind, key] = target
            entries.append(Entry(kind, definition, extra=item.extra(), target=target))
        return entries

    def publish(self) -> None:
        """Make everything visible to clients. Happens when the server starts."""
        with self._lock:
            was_published, self._is_published = self._is_published, True
            if not self._items and not was_published:
                return  # but whatever is added from now on will be visible
            server = self._registry.server
            name = server.name if server is not None else "app"
            self._registry.publish(f"{name}/{self._group}", self._entries())
