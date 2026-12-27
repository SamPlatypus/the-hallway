"""Stage 7: applications with an event loop, and ``async`` functions everywhere."""

from __future__ import annotations

import asyncio
import os
import sys
import textwrap
import threading
import time
import unittest
import warnings
from unittest import mock

from hallway import (
    AsyncClient,
    Client,
    ClientError,
    Connector,
    Context,
    LifecycleError,
    RpcError,
    ToolError,
    TransportError,
    tool,
)
from hallway.aio import in_thread, to_the_end
from hallway.errors import RequestCancelled
from hallway.kit.coroutines import Coroutines, must_not_wait
from hallway.server.core import Feature

from .support import TOKEN, ServerCase, wait_until
from .test_07_connectors import ConnectorCase


class LoopCase(ConnectorCase):
    """Everything is over after ten seconds."""

    def run_async(self, work):
        async def limited():
            await asyncio.wait_for(work(), 10)

        asyncio.run(limited())

    def app(self, start=False, **options):
        return super().app(start=start, **options)

    async def until(self, condition):
        while not condition():
            await asyncio.sleep(0.01)

    async def text_of(self, client, tool, /, **arguments):
        result = await client.call_tool(tool, arguments)
        self.assertFalse(result["isError"], result)
        return result["content"][0]["text"]

    async def complaint_of(self, client, tool, /, **arguments):
        result = await client.call_tool(tool, arguments)
        self.assertTrue(result["isError"], result)
        return result["content"][0]["text"]


class Applications(LoopCase):
    def test_functions_run_in_its_loop(self):
        app = self.app()
        where = {}

        def note(name):
            where[name] = asyncio.get_running_loop()

        @app.tool
        async def order(dish: str) -> str:
            """Orders something."""
            note("tool")
            await self.kitchen.put(dish)
            return await self.ready.get()

        async def days():
            note("index")
            return ["monday", "tuesday"]

        @app.resource("menu://{day}", index=days)
        async def menu(day: str) -> str:
            note("resource")
            return f"soup on {day}"

        async def tastes(value: str):
            note("choices")
            return [taste for taste in ("mild", "hot") if taste.startswith(value)]

        @app.prompt(choices={"taste": tastes})
        async def cook(taste: str) -> str:
            note("prompt")
            return f"Cook something {taste}"

        @app.on("bell")
        async def bell(event) -> None:
            note("event")
            self.rang.set()

        @app.tool
        def old() -> bool:
            """An ordinary function."""
            return must_not_wait()

        async def work():
            self.kitchen, self.ready, self.rang = asyncio.Queue(), asyncio.Queue(), asyncio.Event()

            async def kitchen():
                while True:
                    await self.ready.put(f"{await self.kitchen.get()} is ready")

            cook_ = asyncio.create_task(kitchen())
            async with app:
                async with app.client() as client:
                    self.assertEqual(
                        await self.text_of(client, "order", dish="soup"), "soup is ready"
                    )
                    self.assertEqual(await self.text_of(client, "old"), "false")
                    [content] = await client.read_resource("menu://monday")
                    self.assertEqual(content["text"], "soup on monday")
                    self.assertEqual(len(await client.list_resources()), 2)
                    self.assertEqual(
                        await client.complete({"type": "ref/prompt", "name": "cook"}, "taste", "h"),
                        ["hot"],
                    )
                    found = await client.get_prompt("cook", {"taste": "hot"})
                    self.assertEqual(found["messages"][0]["content"]["text"], "Cook something hot")
                app.events.emit("bell")
                await self.rang.wait()
            cook_.cancel()
            self.assertEqual(
                set(where), {"tool", "resource", "index", "choices", "prompt", "event"}
            )
            self.assertEqual(set(where.values()), {asyncio.get_running_loop()})

        self.run_async(work)
        self.assertNothingLoggedAbove()

    def test_the_loop_goes_on(self):
        app = self.app()

        @app.tool
        def slow() -> str:
            """Keeps its thread busy."""
            time.sleep(0.3)
            return "done"

        async def work():
            async with app, app.client() as client:
                calls = asyncio.gather(*(client.call_tool("slow") for _ in range(3)))
                longest, last = 0.0, time.monotonic()
                started = last
                while not calls.done():
                    await asyncio.sleep(0.01)
                    longest, last = max(longest, time.monotonic() - last), time.monotonic()
                await calls
                self.assertLess(longest, 0.2)
                self.assertLess(time.monotonic() - started, 0.8)  # all at the same time

        self.run_async(work)

    def test_questions(self):
        app = self.app()

        @app.tool
        async def wrong(ctx: Context) -> str:
            """Would stop the whole application."""
            return str(ctx.ask("Which?", size=int))

        @app.tool
        async def right(ctx: Context) -> str:
            """Waits in a thread."""
            found = await asyncio.to_thread(ctx.ask, "Which?", size=int)
            other = await asyncio.to_thread(ctx.call, "double", number=found["size"])
            return f"{other}"

        @app.tool
        async def double(number: int) -> int:
            """Doubles it."""
            return 2 * number

        async def answer(params):
            await asyncio.sleep(0)
            return {"action": "accept", "content": {"size": 21}}

        async def work():
            async with app:
                for protocol in ("auto", "legacy"):
                    async with app.client(protocol=protocol, on_elicit=answer) as client:
                        self.assertEqual(await self.text_of(client, "right"), "42")
                        self.assertIn(
                            "await asyncio.to_thread(ctx.ask",
                            await self.complaint_of(client, "wrong"),
                        )

        self.run_async(work)

    def test_interruptions(self):
        app = self.app()
        ended = []

        @app.tool(timeout=0.1)
        async def slow(name: str) -> None:
            """Takes too long."""
            try:
                await asyncio.sleep(30)
            finally:
                ended.append(name)

        @app.tool
        async def patient() -> None:
            """Waits."""
            try:
                await asyncio.sleep(30)
            finally:
                await asyncio.sleep(0.01)
                ended.append("patient")

        async def work():
            async with app, app.client() as client:
                for number in range(5):  # none of them stays behind
                    self.assertIn(
                        "slow took longer than 0.1 s",
                        await self.complaint_of(client, "slow", name=str(number)),
                    )
                await self.until(lambda: len(ended) == 5)
                call = asyncio.create_task(client.call_tool("patient"))
                await asyncio.sleep(0.1)
                call.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await call
                await self.until(lambda: "patient" in ended)
                # Stopping does not wait for it either.
                call = asyncio.create_task(client.call_tool("patient"))
                await asyncio.sleep(0.1)
            with self.assertRaisesRegex(ClientError, "the connection was closed"):
                await call
            await self.until(lambda: ended.count("patient") == 2)

        self.run_async(work)

    def test_what_goes_wrong(self):
        app = self.app()

        @app.tool
        async def broken(how: str) -> None:
            """Fails."""
            if how == "exit":
                sys.exit(3)
            if how == "cancel":
                raise asyncio.CancelledError
            if how == "tool":
                raise ToolError("The oven is cold.")
            raise ValueError("oh")

        async def work():
            async with app, app.client() as client:
                for how, problem in (
                    ("tool", "The oven is cold."),
                    ("value", "ValueError: oh"),
                    ("exit", "It ended itself (sys.exit)"),
                    ("cancel", "the task was cancelled"),
                ):
                    with self.subTest(how):
                        self.assertIn(problem, await self.complaint_of(client, "broken", how=how))

        self.run_async(work)

    def test_a_start_that_fails(self):
        first, second = self.app(), self.app()
        port = first.http(0, token=TOKEN)

        async def work():
            async with first:
                second.http(port.port, token=TOKEN)
                with self.assertRaisesRegex(TransportError, "in use"):
                    async with second:
                        self.fail("it cannot start")
                with self.assertRaisesRegex(LifecycleError, "running"):
                    async with first:
                        self.fail("it runs already")
                self.assertEqual(first.server.state, "running")  # as if nothing had happened
                async with first.client() as client:
                    await client.ping()

        self.run_async(work)
        self.assertEqual((first.server.state, second.server.state), ("stopped", "failed"))

    def test_cancelled_while_starting(self):
        app = self.app()
        events, entered = [], threading.Event()

        class Slow(Feature):
            def start(self):
                entered.set()
                time.sleep(0.1)
                events.append("started")

            def stop(self):
                time.sleep(0.05)
                events.append("stopped")

        app.server.mount(Slow())

        async def main():
            async with app:
                self.fail("it was cancelled")

        async def work():
            task = asyncio.create_task(main())
            await in_thread(entered.wait)
            task.cancel()
            await asyncio.sleep(0.01)
            task.cancel()  # impatient
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertEqual(events, ["started", "stopped"])

        self.run_async(work)
        self.assertEqual(app.server.state, "stopped")

    def test_stopping_in_the_wrong_way(self):
        """The loop has to go on until the server has ended."""
        app = self.app()

        async def work():
            async with app:
                for action in (app.stop, app.server.restart):
                    with self.assertRaisesRegex(RuntimeError, r"await asyncio.to_thread\(app\."):
                        action()
                await asyncio.to_thread(app.server.restart)
                self.assertEqual(app.server.state, "running")
                await asyncio.to_thread(app.stop)
            self.assertEqual(app.server.state, "stopped")
            app.start()  # not in this loop, so that is possible
            app.stop()

        self.run_async(work)

    def test_twice(self):
        """Each time in another loop."""
        app = self.app()

        @app.tool
        async def hello() -> str:
            """Says it."""
            await asyncio.sleep(0)
            return "hello"

        async def work():
            async with app, app.client() as client:
                self.assertEqual(await self.text_of(client, "hello"), "hello")

        self.run_async(work)
        self.run_async(work)
        app.start()  # and without one
        self.assertEqual(self.text(self.ask(app), "hello"), "hello")


class WithoutALoop(ConnectorCase):
    """The application is an ordinary one, but some functions are ``async``."""

    def threads(self):
        return [thread for thread in threading.enumerate() if thread.name == "hallway-async"]

    def test_they_share_one(self):
        app = self.app()
        loops = []

        @app.tool
        async def first() -> str:
            """Opens a connection."""
            loops.append(asyncio.get_running_loop())
            self.queue = asyncio.Queue()
            self.task = asyncio.create_task(self.count())
            return "open"

        @app.tool
        async def second() -> int:
            """Uses it."""
            loops.append(asyncio.get_running_loop())
            return await self.queue.get()

        self.assertEqual(self.threads(), [])
        client = self.ask(app)
        self.text(client, "first")
        self.assertEqual([self.text(client, "second") for _ in range(3)], ["0", "1", "2"])
        self.assertEqual(len(set(loops)), 1)
        self.assertEqual(len(self.threads()), 1)
        app.stop()
        self.assertEqual(self.threads(), [])
        self.assertTrue(self.task.cancelled())
        self.assertTrue(loops[0].is_closed())
        app.start()
        self.text(self.ask(app), "first")
        app.stop()

    async def count(self):
        number = 0
        while True:
            await self.queue.put(number)
            number += 1
            await asyncio.sleep(0.01)

    def test_a_connector(self):
        history = []

        class Radio(Connector):
            async def open(self):
                self.loop = asyncio.get_running_loop()
                self.lines = asyncio.Queue()
                history.append("open")

            async def watch(self):
                try:
                    while True:
                        self.emit("said", text=await self.lines.get())
                finally:
                    await asyncio.sleep(0.02)
                    history.append("not watched any more")

            async def close(self):
                assert asyncio.get_running_loop() is self.loop
                history.append("close")

            @tool
            async def say(self, text: str) -> str:
                """Says something."""
                await self.lines.put(text)
                return "said"

        app = self.app()
        seen = []
        app.events.listen(lambda event: seen.append(event.data["text"]), "radio.said")
        app.connectors.plug("radio", Radio)
        self.text(self.ask(app), "radio_say", text="hello")
        wait_until(lambda: seen == ["hello"])
        started = time.monotonic()
        app.stop()
        self.assertLess(time.monotonic() - started, 1)
        self.assertEqual(history, ["open", "not watched any more", "close"])
        self.assertNothingLoggedAbove()

    def test_waiting_in_the_wrong_way(self):
        class Wrong(Connector):
            async def watch(self):
                self.wait(60)

        app = self.app()
        app.connectors.plug("wrong", Wrong)
        self.assertLogged("await asyncio.sleep")


class Plugins(ConnectorCase):
    """They have a process of their own, and a loop in there."""

    def plugin(self, code, **options):
        folder = self.tempdir()
        with open(os.path.join(folder, "demo.py"), "w") as file:
            file.write(
                "import asyncio\nfrom hallway import Context, tool\n" + textwrap.dedent(code)
            )
        self.folder = os.path.join(self.tempdir(), "home")
        return self.app(plugins=[folder], home=self.folder, **options)

    def test_the_loop_lasts(self):
        app = self.plugin('''
            state = {}

            async def count():
                while True:
                    await state["queue"].put(len(state))
                    await asyncio.sleep(0.01)

            @tool
            async def first() -> str:
                """Opens a connection."""
                state["queue"] = asyncio.Queue()
                state["task"] = asyncio.create_task(count())
                return "open"

            @tool
            async def second() -> int:
                """Uses it."""
                return await state["queue"].get()
        ''')
        client = self.ask(app)
        self.text(client, "first")
        self.assertEqual([self.text(client, "second") for _ in range(3)], ["2", "2", "2"])
        app.stop()
        self.assertNothingLoggedAbove()

    def test_questions(self):
        app = self.plugin('''
            @tool
            async def directly(ctx: Context) -> str:
                """Nobody else needs this loop."""
                return str(ctx.ask("Which?", size=int)["size"])

            @tool
            async def both(ctx: Context) -> str:
                """Two at the same time, which come one after the other."""
                found = await asyncio.gather(
                    asyncio.to_thread(ctx.confirm, "One?"),
                    asyncio.to_thread(ctx.confirm, "Two?"),
                )
                return str(found)

            @tool
            async def not_waiting(ctx: Context) -> str:
                """Its question comes too late."""
                asyncio.get_running_loop().call_later(0.05, print)
                asyncio.get_running_loop().run_in_executor(None, late, ctx)
                return "done"

            def late(ctx):
                import time
                time.sleep(0.2)
                ctx.progress(1)
                ctx.ask("Too late?", a=int)
        ''')
        for protocol in ("auto", "legacy"):
            client = self.ask(
                app,
                protocol=protocol,
                on_elicit=lambda params: {"action": "accept", "content": {"size": 5}},
            )
            with self.subTest(protocol):
                self.assertEqual(self.text(client, "directly"), "5")
                self.assertEqual(self.text(client, "both"), "[True, True]")
                self.assertEqual(self.text(client, "not_waiting"), "done")
                time.sleep(0.3)
                self.assertEqual(self.text(client, "directly"), "5")

    def test_it_can_tidy_up(self):
        app = self.plugin('''
            @tool(timeout=0.5)
            async def slow(ctx: Context) -> None:
                """Takes too long."""
                try:
                    await asyncio.sleep(30)
                finally:
                    await asyncio.sleep(0.01)
                    with open(ctx.data_dir + "/ended", "w") as file:
                        file.write("yes")
        ''')
        self.assertIn("0.5 s", self.complaint(self.ask(app), "slow"))
        path = os.path.join(self.folder, "data", "demo", "ended")
        wait_until(lambda: os.path.exists(path), what=f"{path}")

    def test_in_the_same_process(self):
        """Where there are no others, such as on iOS."""
        from hallway.sandbox.pool import Sandbox

        app = self.plugin(
            '''
            @tool
            async def ask(ctx: Context) -> str:
                """Asks."""
                await asyncio.sleep(0)
                return str(ctx.ask("Which?", size=int)["size"])
            ''',
            sandbox=Sandbox(isolate=False),
        )
        client = self.ask(app, on_elicit=lambda _: {"action": "accept", "content": {"size": 7}})
        self.assertEqual(self.text(client, "ask"), "7")


class Clients(LoopCase):
    def app(self, **options):
        app = super().app(**options)
        self.running = threading.Event()
        self.cancelled = threading.Event()

        @app.tool
        def count(ctx: Context, to: int) -> str:
            """Counts."""
            for number in range(to):
                ctx.progress(number + 1, to)
            ctx.log("counted")
            return "done"

        @app.tool
        def wait(ctx: Context) -> str:
            """Waits until it is cancelled."""
            self.running.set()
            try:
                while True:
                    ctx.progress(0)
                    time.sleep(0.01)
            finally:
                self.cancelled.set()

        @app.tool
        def grow(ctx: Context) -> str:
            """Changes a resource."""
            ctx.updated("counter://now")
            return "bigger"

        @app.resource("counter://now")
        def counter() -> int:
            return 5

        return app

    def test_everything(self):
        app = self.app()
        http = app.http(0, token=TOKEN)

        async def work():
            async with app:
                for protocol in ("auto", "legacy"):
                    notes = []
                    options = {
                        "protocol": protocol,
                        "log_level": "info",
                        "on_log": lambda params, notes=notes: notes.append(self.is_here()),
                    }
                    for client in (
                        app.client(**options),
                        Client.http(http.url, token=TOKEN, **options),
                    ):
                        with self.subTest(protocol, kind=type(client._link).__name__):
                            async with client as asking:
                                self.assertIsInstance(asking, AsyncClient)
                                await self.use(asking)
                            self.assertFalse(asking.is_open)
                    self.assertEqual(notes, [True] * 6)

        self.run_async(work)

    def is_here(self):
        """Whether a callback runs in the loop."""
        return must_not_wait() and threading.current_thread() is threading.main_thread()

    async def use(self, client):
        self.assertTrue(client.is_open)
        self.assertEqual(client.server_info["name"], "x")
        self.assertIn("tools", client.capabilities)
        self.assertIsNone(client.instructions)
        self.assertRegex(client.protocol_version, r"^20\d\d-")
        self.assertEqual(
            sorted(each["name"] for each in await client.list_tools()), ["count", "grow", "wait"]
        )
        self.assertEqual([r["uri"] for r in await client.list_resources()], ["counter://now"])
        self.assertEqual(await client.list_resource_templates(), [])
        self.assertEqual(await client.list_prompts(), [])
        await client.ping()
        steps = []

        async def step(done, total, message):
            self.assertTrue(self.is_here())
            await asyncio.sleep(0)
            steps.append(done)

        await client.call_tool("count", {"to": 1}, on_progress=step)
        await client.call_tool(
            "count", {"to": 1}, on_progress=lambda *_: steps.append(self.is_here())
        )
        self.assertEqual(steps, [1, True])
        found = await client.request("tools/call", {"name": "count", "arguments": {"to": 0}})
        self.assertEqual(found["content"][0]["text"], "done")
        with self.assertRaises(RpcError):
            await client.read_resource("counter://then")
        with self.assertRaisesRegex(ClientError, "was not answered within 0.05 s"):
            await client.call_tool("wait", timeout=0.05)
        await self.until_cancelled()
        call = asyncio.create_task(client.call_tool("wait"))
        while not self.running.is_set():
            await asyncio.sleep(0.01)
        call.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await call
        await self.until_cancelled()

    async def until_cancelled(self):
        """The server knows that nobody waits for the answer any more."""
        self.assertTrue(await in_thread(self.cancelled.wait, 5))
        self.cancelled.clear()
        self.running.clear()

    def test_changes(self):
        app = self.app()

        async def work():
            async with app, app.client() as client:
                async with client.listen(uris=["counter://now"], tools=True) as changes:
                    self.assertTrue(changes.honored["toolsListChanged"])
                    await client.call_tool("grow")
                    method, params = await changes.get(timeout=5)
                    self.assertEqual(method, "notifications/resources/updated")
                    self.assertEqual(params["uri"], "counter://now")
                    self.assertIsNone(await changes.get(timeout=0.02))
                    app.tools.remove("wait")
                    async for method, _ in changes:
                        self.assertEqual(method, "notifications/tools/list_changed")
                        break
                self.assertIsNone(await changes.get())
                with self.assertRaisesRegex(ClientError, "async with"):
                    await client.listen().get()
            async with app, app.client(protocol="legacy") as client:
                with self.assertRaisesRegex(ClientError, "too old"):
                    await client.listen(tools=True).__aenter__()

        self.run_async(work)

    def test_when_the_server_ends(self):
        app = self.app()
        lost = []

        async def work():
            await app.__aenter__()
            inside = Client.in_process(app.server, on_lost=lost.append)
            async with inside as client, client.listen(tools=True) as changes:
                task = asyncio.create_task(self.all_of(changes))
                await asyncio.sleep(0.05)
                await app.__aexit__()
                await task
                await self.until(lambda: not client.is_open)
                with self.assertRaisesRegex(ClientError, "the connection was closed"):
                    await client.list_tools()
            self.assertEqual(lost, ["the connection was closed"])

        self.run_async(work)

    async def all_of(self, changes):
        with_error = None
        try:
            async for _ in changes:
                pass
        except ClientError as exc:
            with_error = exc
        return with_error

    def test_nobody_is_there(self):
        async def work():
            with self.assertRaisesRegex(ClientError, "cannot connect"):
                async with Client.http("http://127.0.0.1:1/mcp"):
                    self.fail("there is no server")

        self.run_async(work)

    def test_a_program(self):
        code = "import sys; print(sys.argv[1], flush=True); sys.stdin.read()"

        async def work():
            client = Client.stdio([sys.executable, "-c", code, "nonsense"], discover_seconds=30)
            task = asyncio.create_task(client.__aenter__())
            await asyncio.sleep(0.2)
            task.cancel()  # it would take half a minute otherwise
            with self.assertRaises(asyncio.CancelledError):
                await task
            while client._link.process.poll() is None:
                await asyncio.sleep(0.01)

        self.run_async(work)


class TheLoop(ServerCase):
    """What :mod:`hallway.kit.coroutines` promises, one thing at a time."""

    def setUp(self):
        super().setUp()
        self.coroutines = Coroutines()
        self.addCleanup(self.coroutines.close)
        self.begun, self.ended = threading.Event(), []

    async def patient(self):
        self.begun.set()
        try:
            await asyncio.sleep(30)
        finally:
            await asyncio.sleep(0.05)
            self.ended.append(True)

    def start(self):
        running = self.coroutines.start(self.patient())
        self.assertTrue(self.begun.wait(5))
        return running

    def test_interrupted_twice(self):
        """The second time must not end the tidying up."""
        running = self.start()
        for _ in range(3):
            running.interrupt()
            time.sleep(0.01)
        with self.assertRaises(RequestCancelled):
            running.result()
        self.assertEqual(self.ended, [True])

    def test_closing_waits(self):
        running = self.start()
        self.coroutines.close()
        self.assertEqual(self.ended, [True])
        self.assertTrue(running.wait(0))

    def test_interrupted_before_it_began(self):
        is_busy, free = threading.Event(), threading.Event()

        async def busy():
            is_busy.set()
            free.wait(5)

        with warnings.catch_warnings():
            warnings.simplefilter("error")
            self.coroutines.start(busy())
            is_busy.wait(5)  # so that nothing else can begin
            running = self.coroutines.start(self.patient())
            running.interrupt()
            free.set()
            with self.assertRaises(RequestCancelled):
                running.result()
        self.assertFalse(self.begun.is_set())

    @mock.patch("hallway.kit.coroutines._CLOSE_SECONDS", 0.05)
    def test_it_does_not_want_to_end(self):
        async def stubborn():
            self.begun.set()
            while not self.ended:
                try:
                    await asyncio.sleep(0.01)
                except asyncio.CancelledError:
                    pass

        self.coroutines.start(stubborn())
        self.begun.wait(5)
        self.coroutines.close()
        self.assertLogged("does not end although it was cancelled")
        self.ended.append(True)

    def test_a_loop_that_was_closed(self):
        loop = asyncio.new_event_loop()
        self.coroutines.use(loop)
        loop.close()
        never = self.patient()
        with self.assertRaisesRegex(RuntimeError, "closed"):
            self.coroutines.finish(never)
        never.close()


class Threads(LoopCase):
    def test_to_the_end(self):
        """Something that was begun is finished, although nobody waits any more."""
        done = []

        def slow():
            time.sleep(0.1)
            done.append(True)

        async def work():
            task = asyncio.create_task(to_the_end(slow))
            await asyncio.sleep(0.02)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertEqual(done, [True])

        self.run_async(work)

    def test_results(self):
        async def work():
            self.assertEqual(await in_thread(max, 3, 5), 5)
            self.assertEqual(await in_thread(sorted, [2, 1], reverse=True), [2, 1])
            with self.assertRaisesRegex(ValueError, "oh"):
                await in_thread(self.fail_with_value)

        self.run_async(work)

    def fail_with_value(self):
        raise ValueError("oh")


if __name__ == "__main__":
    unittest.main()
