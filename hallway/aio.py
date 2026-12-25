"""For applications with an event loop, such as bots, web applications and many apps.

Nothing in here has to be imported. ``async with`` is enough::

    app = Hallway("kitchen")

    @app.tool
    async def order(dish: str) -> str:
        \"\"\"Orders something to eat.\"\"\"
        return await restaurant.order(dish)     # in the loop of the application

    async def main():
        async with app:
            async with app.client() as client:
                print(await client.call_tool("order", {"dish": "soup"}))

    asyncio.run(main())

The server itself does not run in the loop but in its threads, so it goes on when
the application is busy. The client uses a thread for each call, too. That costs
less than the rest of a call, and there is only one client to keep right.
"""

from __future__ import annotations

import asyncio
import contextlib
import threading

from .client import Client, ClientError
from .server.cancel import CancelToken

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Iterable, Mapping
    from typing import Any, TypeVar

    from .client import Subscription
    from .client.client import Progress

    Result = TypeVar("Result")
    Event = tuple[str, dict[str, Any]]

running_loop = asyncio.get_running_loop

#: The callbacks of a client. All of them run in the loop, too.
_CALLBACKS = ("_on_elicit", "_on_url", "_on_sample", "_on_log", "_on_change", "_on_lost")


async def in_thread(
    function: Callable[..., Result],
    /,
    *args: Any,
    on_cancel: Callable[[], object] | None = None,
    **options: Any,
) -> Result:
    """Like :func:`asyncio.to_thread`, for something that may take minutes.

    The threads for that function are few, and the application needs them. If the
    task is cancelled, ``on_cancel`` ends what goes on in the thread.
    """
    loop = asyncio.get_running_loop()
    future: asyncio.Future[Result] = loop.create_future()

    def finish(result: Any, error: BaseException | None) -> None:
        if future.done():
            return  # nobody waits for it any more
        if error is None:
            future.set_result(result)
        else:
            future.set_exception(error)

    def work() -> None:
        result, error = None, None
        try:
            result = function(*args, **options)
        except BaseException as exc:
            error = exc
        with contextlib.suppress(RuntimeError):  # the loop has been closed
            loop.call_soon_threadsafe(finish, result, error)

    threading.Thread(target=work, name="hallway-aio", daemon=True).start()
    try:
        return await future
    except asyncio.CancelledError:
        if on_cancel is not None:
            # It may have to send something, for which the loop must not wait.
            threading.Thread(target=on_cancel, name="hallway-aio", daemon=True).start()
        raise


async def to_the_end(
    function: Callable[[], object], *, undo: Callable[[], object] | None = None
) -> None:
    """Do something in a thread that must not be left half done.

    If the task is cancelled, that takes effect afterwards, and after ``undo``.
    """
    task = asyncio.ensure_future(in_thread(function))
    interruption: asyncio.CancelledError | None = None
    while not task.done():
        try:
            await asyncio.wait([task])
        except asyncio.CancelledError as exc:
            interruption = exc
    if interruption is None:
        task.result()
        return
    if undo is not None and not task.cancelled() and task.exception() is None:
        await to_the_end(undo)
    raise interruption


class AsyncClient:
    """What ``async with`` makes of a :class:`~hallway.Client`. Its methods are awaited.

    If a task is cancelled, so is its request. The functions that were given to the
    client, such as ``on_elicit``, run in the event loop, and may be ``async``.
    """

    def __init__(self, client: Client) -> None:
        #: The client that does the work.
        self.client = client
        self._loop: asyncio.AbstractEventLoop | None = None

    # -- opening and closing ---------------------------------------------

    async def connect(self) -> AsyncClient:
        """Open the connection. ``async with`` does that, and closes it as well."""
        if self._loop is None:
            self._loop = asyncio.get_running_loop()
            for name in _CALLBACKS:
                setattr(self.client, name, self._in_loop(getattr(self.client, name)))
        await in_thread(self.client.connect, on_cancel=self.client.close)
        return self

    async def close(self) -> None:
        await to_the_end(self.client.close)

    @property
    def is_open(self) -> bool:
        """Whether the server can be reached, as far as is known without asking."""
        return self.client.is_open

    @property
    def protocol_version(self) -> str:
        return self.client.protocol_version

    @property
    def server_info(self) -> dict[str, Any]:
        """The ``name`` and ``version`` of the server."""
        return self.client.server_info

    @property
    def capabilities(self) -> dict[str, Any]:
        return self.client.capabilities

    @property
    def instructions(self) -> str | None:
        """What the server says about how to use it."""
        return self.client.instructions

    def _in_loop(self, function: Callable[..., Any] | None) -> Callable[..., Any] | None:
        """The same function, for the threads of the client. They wait for what it returns."""
        if function is None:
            return None
        loop = self._loop
        assert loop is not None

        async def call(*args: Any) -> Any:
            value = function(*args)
            return await value if hasattr(value, "__await__") else value

        def wait(*args: Any) -> Any:
            work = call(*args)
            try:
                return asyncio.run_coroutine_threadsafe(work, loop).result()
            except RuntimeError:
                work.close()  # the loop has been closed, so it will never run
                raise

        return wait

    # -- requests --------------------------------------------------------

    async def _ask(
        self,
        function: Callable[..., Result],
        *args: Any,
        on_progress: Progress | None = None,
        **options: Any,
    ) -> Result:
        """Do something that can be cancelled and may report progress."""
        token = CancelToken()
        return await in_thread(
            function,
            *args,
            on_progress=self._in_loop(on_progress),
            cancel=token,
            on_cancel=token.cancel,
            **options,
        )

    async def request(
        self,
        method: str,
        params: Mapping[str, Any] | None = None,
        *,
        timeout: float | None = None,
        on_progress: Progress | None = None,
    ) -> dict[str, Any]:
        """Send any request. See :meth:`Client.request`."""
        return await self._ask(
            self.client.request, method, params, timeout=timeout, on_progress=on_progress
        )

    async def list_tools(self) -> list[dict[str, Any]]:
        return await in_thread(self.client.list_tools)

    async def call_tool(
        self,
        name: str,
        arguments: Mapping[str, Any] | None = None,
        *,
        timeout: float | None = None,
        on_progress: Progress | None = None,
        max_text: int | None = None,
    ) -> dict[str, Any]:
        """Run a tool. Check ``isError`` in the result: tools report problems there."""
        return await self._ask(
            self.client.call_tool,
            name,
            arguments,
            timeout=timeout,
            on_progress=on_progress,
            max_text=max_text,
        )

    async def list_resources(self) -> list[dict[str, Any]]:
        return await in_thread(self.client.list_resources)

    async def list_resource_templates(self) -> list[dict[str, Any]]:
        return await in_thread(self.client.list_resource_templates)

    async def read_resource(
        self, uri: str, *, timeout: float | None = None, on_progress: Progress | None = None
    ) -> list[dict[str, Any]]:
        return await self._ask(
            self.client.read_resource, uri, timeout=timeout, on_progress=on_progress
        )

    async def list_prompts(self) -> list[dict[str, Any]]:
        return await in_thread(self.client.list_prompts)

    async def get_prompt(
        self,
        name: str,
        arguments: Mapping[str, str] | None = None,
        *,
        timeout: float | None = None,
        on_progress: Progress | None = None,
    ) -> dict[str, Any]:
        return await self._ask(
            self.client.get_prompt, name, arguments, timeout=timeout, on_progress=on_progress
        )

    async def complete(
        self,
        ref: Mapping[str, Any],
        argument: str,
        value: str,
        context: Mapping[str, str] | None = None,
    ) -> list[str]:
        """Suggestions for an argument of a prompt or of a resource template."""
        return await in_thread(self.client.complete, ref, argument, value, context)

    async def ping(self) -> None:
        """Check that the server responds."""
        await in_thread(self.client.ping)

    def listen(
        self,
        *,
        tools: bool = False,
        prompts: bool = False,
        resources: bool = False,
        uris: Iterable[str] = (),
    ) -> AsyncSubscription:
        """Learn about changes::

        async with client.listen(uris=["file:///sdcard/todo.md"]) as changes:
            async for method, params in changes:
                ...

        This is for servers of the current protocol. Older ones call ``on_change``.
        """
        wanted = {"tools": tools, "prompts": prompts, "resources": resources, "uris": list(uris)}
        return AsyncSubscription(self.client, wanted)


class AsyncSubscription:
    """The changes that a server reports. Made by :meth:`AsyncClient.listen`."""

    def __init__(self, client: Client, wanted: dict[str, Any]) -> None:
        self._client = client
        self._wanted = wanted
        self._subscription: Subscription | None = None
        self._news: asyncio.Queue[Event | None] = asyncio.Queue()
        self._is_unwanted = False

    async def __aenter__(self) -> AsyncSubscription:
        loop = asyncio.get_running_loop()

        def put(event: Event | None) -> None:
            loop.call_soon_threadsafe(self._news.put_nowait, event)

        def begin() -> None:
            self._subscription = self._client.listen(
                **self._wanted,
                on_event=lambda method, params: put((method, params)),
                on_end=lambda _: put(None),
            )
            if self._is_unwanted:
                self._subscription.close()

        await in_thread(begin, on_cancel=self._give_up)
        return self

    def _give_up(self) -> None:
        self._is_unwanted = True
        if self._subscription is not None:
            self._subscription.close()

    async def __aexit__(self, *_: object) -> None:
        if self._subscription is not None:
            await to_the_end(self._subscription.close)

    @property
    def honored(self) -> dict[str, Any]:
        """What the server has agreed to report."""
        return {} if self._subscription is None else self._subscription.honored

    async def get(self, timeout: float | None = None) -> Event | None:
        """The next change, or ``None`` if there is none in time, or after the end."""
        if self._subscription is None:
            raise ClientError("use it in an async with statement")
        if self._news.empty() and self._subscription.closed:
            return None
        try:
            return await asyncio.wait_for(self._news.get(), timeout)
        except asyncio.TimeoutError:
            return None

    async def __aiter__(self) -> AsyncIterator[Event]:
        while True:
            event = await self.get()
            if event is None:
                if self._subscription is not None and self._subscription.error is not None:
                    raise self._subscription.error
                return
            yield event
