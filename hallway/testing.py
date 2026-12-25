"""Trying out tools, resources and prompts in tests, without a server, a client or a model.

::

    from hallway.testing import FakeContext, fill, handle, load, plug, read, run

    plugin = load("~/.hallway/plugins/greet.py")
    lamp = load("~/.hallway/connectors/lamp.py")

    class GreetTest(unittest.TestCase):
        def test_asks_for_the_name(self):
            ctx = FakeContext(answers=[{"name": "Ada"}])
            result = run(plugin.greet, ctx=ctx)
            self.assertEqual(result.text, "Hello Ada!")
            self.assertEqual(ctx.questions, ["What is your name?"])

        def test_there_is_a_note_for_today(self):
            self.assertIn("milk", read(plugin.note, "notes://today").text)

        def test_plans_with_the_note(self):
            ctx = FakeContext(offers={"notes://today": "Buy milk"})
            self.assertIn("Buy milk", fill(load("~/.hallway/prompts/plan.md"), ctx=ctx).text)

        def test_tells_when_somebody_comes_home(self):
            ctx = FakeContext()
            handle(plugin.welcome, "home.arrived", ctx=ctx, name="Ada")
            self.assertEqual(ctx.emitted, [("greet.said", {"to": "Ada"})])

        def test_the_lamp(self):
            with plug(lamp.Lamp, address="127.0.0.1:5000") as plugged:
                self.assertEqual(plugged.run("switch", on=True).text, "It is on.")
                self.assertEqual(plugged.wait_for("pressed").data, {"button": "left"})
"""

from __future__ import annotations

import os

from .device.paths import expand_path
from .errors import NotFound, ToolError
from .kit.context import Context, ContextLink

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping
    from typing import Any

    from .events.event import Event


class Outcome:
    """What a client would receive."""

    def __init__(self, result: dict[str, Any], data: Any = None) -> None:
        #: The complete result, in the form of the protocol.
        self.result = result
        self._data = data

    @property
    def text(self) -> str:
        """All text in the result: what a model would read."""
        return "\n".join(
            block["text"] for block in self.result["content"] if block["type"] == "text"
        )

    @property
    def data(self) -> Any:
        """The structured data, if the tool returns any.

        With ``FakeContext(wants_data=True)``, also that of a :class:`Reply`.
        """
        return self.result.get("structuredContent", self._data)

    @property
    def is_error(self) -> bool:
        return bool(self.result.get("isError"))

    def __repr__(self) -> str:
        return f"<Outcome {'error ' if self.is_error else ''}{self.text!r}>"


class FakeContext(Context):
    """Plays the part of the client and the user.

    ``answers`` are what the user answers, one after the other: a dict with the
    values of a form, True to confirm, or None to decline. ``samples`` are the
    texts that a language model produces. ``offers`` is what the server offers:
    the names of tools and prompts and the addresses of resources, each with the
    result, or with a function that returns it. With ``wants_data``, it plays the
    part of a prompt or another tool instead of a client.
    """

    def __init__(
        self,
        *,
        answers: Iterable[dict[str, Any] | bool | None] | None = None,
        samples: Iterable[str] | None = None,
        roots: Iterable[dict[str, Any]] | None = None,
        offers: Mapping[str, Any] | None = None,
        data_dir: str | None = None,
        client: str = "test",
        wants_data: bool = False,
    ) -> None:
        self._fake = _FakeLink(answers, samples, roots, offers or {}, data_dir)
        self._fake.client = client
        self._fake.is_inner = wants_data
        super().__init__(self._fake)

    @property
    def questions(self) -> list[str]:
        """What the user was asked."""
        return self._fake.questions

    @property
    def prompts(self) -> list[str]:
        """What the language model was asked."""
        return self._fake.prompts

    @property
    def messages(self) -> list[Any]:
        """What was sent with :meth:`log`."""
        return self._fake.messages

    @property
    def steps(self) -> list[tuple[float, float | None, str | None]]:
        """What was sent with :meth:`progress`."""
        return self._fake.steps

    @property
    def updates(self) -> list[str]:
        """The addresses that were given to :meth:`updated`."""
        return self._fake.updates

    @property
    def used(self) -> list[tuple[str, dict[str, Any]]]:
        """What of the ``offers`` was used, and with which arguments."""
        return self._fake.used

    @property
    def emitted(self) -> list[tuple[str, dict[str, Any]]]:
        """The names and the data of the events that were sent with :meth:`emit`."""
        return self._fake.emitted


class _FakeLink(ContextLink):
    def __init__(
        self,
        answers: Iterable[dict[str, Any] | bool | None] | None,
        samples: Iterable[str] | None,
        roots: Iterable[dict[str, Any]] | None,
        offers: Mapping[str, Any],
        data_dir: str | None,
    ) -> None:
        offered = {"elicitation": answers, "sampling": samples, "roots": roots}
        self.abilities = frozenset(name for name, given in offered.items() if given is not None)
        self._answers = list(answers or ())
        self._samples = list(samples or ())
        self._roots = list(roots or ())
        self._offers = offers
        self._data_dir = data_dir
        self.questions: list[str] = []
        self.prompts: list[str] = []
        self.messages: list[Any] = []
        self.steps: list[tuple[float, float | None, str | None]] = []
        self.updates: list[str] = []
        self.used: list[tuple[str, dict[str, Any]]] = []
        self.emitted: list[tuple[str, dict[str, Any]]] = []

    @property
    def data_dir(self) -> str:  # type: ignore[override]
        """A temporary directory, unless another was given."""
        if self._data_dir is None:
            import shutil
            import tempfile
            import weakref

            self._data_dir = tempfile.mkdtemp(prefix="hallway-")
            weakref.finalize(self, shutil.rmtree, self._data_dir, ignore_errors=True)
        return self._data_dir

    def progress(self, done: float, total: float | None, message: str | None) -> None:
        self.steps.append((done, total, message))

    def log(self, level: str, data: Any) -> None:
        self.messages.append(data)

    def updated(self, uri: str) -> None:
        self.updates.append(uri)

    def use(self, kind: str, key: str, arguments: dict[str, Any]) -> dict[str, Any]:
        from .kit import content
        from .prompts.prompt import to_messages

        if kind == "event":
            from .events.event import check_name, to_text

            check_name(key)
            to_text(arguments)
            self.emitted.append((key, arguments))
            return {}
        self.used.append((key, arguments))
        if key not in self._offers:
            raise NotFound(f"there is no {key}; add it to FakeContext(offers={{...}})")
        value = self._offers[key]
        if callable(value):
            value = value(**arguments)
        if kind == "resource":
            return {"contents": content.contents(value, key)}
        if kind == "prompt":
            return {"messages": to_messages(value)}
        items = value if isinstance(value, list) else [value]
        is_shown = any(isinstance(item, content.Content) for item in items)
        structured = not (is_shown or isinstance(value, str))
        return content.to_result(value, structured=structured, with_data=True)

    def ask(self, requests: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
        return {key: self._answer(request) for key, request in requests.items()}

    def _answer(self, request: dict[str, Any]) -> dict[str, Any]:
        if request["method"] == "roots/list":
            return {"roots": self._roots}
        params = request["params"]
        if request["method"] == "sampling/createMessage":
            self.prompts.append(params["messages"][-1]["content"]["text"])
            if not self._samples:
                raise AssertionError(f"no sample is left for: {self.prompts[-1]}")
            content = {"type": "text", "text": self._samples.pop(0)}
            return {"role": "assistant", "content": content, "model": "fake"}
        self.questions.append(params["message"])
        if not self._answers:
            raise AssertionError(f"no answer is left for: {self.questions[-1]}")
        answer = self._answers.pop(0)
        if answer is None or answer is False:
            return {"action": "decline"}
        return {"action": "accept", "content": {} if answer is True else answer}


def run(tool: Any, /, *, ctx: Context | None = None, **arguments: Any) -> Outcome:
    """Call a tool the way a server does: with the same checks and repairs.

    ``tool`` is a function (with or without ``@tool``), a :class:`Tool` or a
    class derived from it. Arguments are what a client sends, so a date is a
    text. A :class:`ToolError` becomes a result; any other error is raised.
    """
    from .kit.content import error_result, finish
    from .kit.item import items_of
    from .kit.reply import DATA
    from .protocol.versions import LATEST_MODERN
    from .registry import definitions
    from .registry.registry import Entry
    from .tools.checks import check_arguments, check_result
    from .tools.tool import FunctionTool

    [item] = items_of(tool) or [FunctionTool(tool)]
    entry = Entry("tool", definitions.check("tool", item.definition()))
    entry.key = item.key
    try:
        arguments = check_arguments(entry, arguments)
        result = item.handle(arguments, FakeContext() if ctx is None else ctx)
        check_result(entry, result)
    except ToolError as exc:
        result = error_result(str(exc))
    return Outcome(finish(result, LATEST_MODERN, 1 << 30), result.get(DATA))


class Reading:
    """What a client would receive for a resource."""

    def __init__(self, contents: list[dict[str, Any]]) -> None:
        #: The complete contents, in the form of the protocol.
        self.contents = contents

    @property
    def text(self) -> str:
        """All text in it."""
        return "\n".join(item["text"] for item in self.contents if "text" in item)

    @property
    def data(self) -> bytes:
        """The first content that is not text."""
        import base64

        for item in self.contents:
            if "blob" in item:
                return base64.b64decode(item["blob"])
        raise AssertionError("there is only text")

    @property
    def mime_type(self) -> str | None:
        return self.contents[0].get("mimeType") if self.contents else None

    def __repr__(self) -> str:
        return f"<Reading {self.contents!r}>"


def read(resource: Any, uri: str, /, *, ctx: Context | None = None) -> Reading:
    """Read an address the way a server does: with the same checks.

    ``resource`` is a function with ``@resource``, a :class:`Resource` or a class
    derived from it. If there is nothing under the address, :class:`NotFound` is
    raised, and :class:`RpcError` if a value in it is wrong.
    """
    from .errors import NotFound
    from .kit.item import items_of
    from .protocol.uri import normalize
    from .protocol.uri_template import Template
    from .registry import definitions
    from .registry.registry import Entry
    from .resources.checks import check_values

    for item in items_of(resource):
        values = Template(item.key).match(normalize(uri))
        if values is not None:
            definition = definitions.check(item.kind, item.definition())
            entry = Entry(item.kind, definition, extra=item.extra())
            params = {"uri": uri, "arguments": check_values(entry, uri, values)}
            return Reading(item.handle(params, FakeContext() if ctx is None else ctx)["contents"])
    raise NotFound(f"{resource!r} has nothing under {uri}")


class Filled:
    """What a client would receive for a prompt."""

    def __init__(self, messages: list[dict[str, Any]]) -> None:
        #: Who says what, in the form of the protocol.
        self.messages = messages

    @property
    def text(self) -> str:
        """All text in it, whoever says it."""
        from .kit.reply import text_of

        return text_of([message["content"] for message in self.messages], "\n\n")

    def __repr__(self) -> str:
        return f"<Filled {self.messages!r}>"


def fill(prompt: Any, /, *, ctx: Context | None = None, **arguments: Any) -> Filled:
    """Fill in a prompt the way a server does: with the same checks.

    ``prompt`` is a function with ``@prompt``, a :class:`Prompt` or a class
    derived from it, or what :func:`load` returns for a text file. Raises
    :class:`RpcError` if an argument is missing or wrong.
    """
    from .kit.item import items_of
    from .prompts.feature import check_arguments
    from .prompts.prompt import FunctionPrompt
    from .registry import definitions
    from .registry.registry import Entry

    [item] = items_of(prompt) or [FunctionPrompt(prompt)]
    definition = definitions.check("prompt", item.definition())
    entry = Entry("prompt", definition, extra=item.extra())
    entry.key = item.key
    params = {"arguments": check_arguments(entry, arguments), "max_text": None}
    return Filled(item.handle(params, FakeContext() if ctx is None else ctx)["messages"])


def handle(handler: Any, event: str, /, *, ctx: Context | None = None, **data: Any) -> None:
    """Let a handler deal with an event the way a server does: with the same checks.

    ``handler`` is a function with ``@on``. Raises :class:`ToolError` if the event
    is not one that it wants, or if the data are not what it needs.
    """
    import time

    from .events.event import Event, check_name, to_text
    from .events.handler import KIND, params_for
    from .kit.item import items_of
    from .registry import definitions
    from .registry.registry import Entry

    check_name(event)
    to_text(data)
    items = [item for item in items_of(handler) if item.kind == KIND]
    if not items:
        raise ToolError(f"{handler!r} has no @on")
    item = items[0]
    entry = Entry(KIND, definitions.check(KIND, item.definition()))
    entry.key = item.key
    params = params_for(entry, Event(1, time.time(), event, data, "test"))
    item.handle(params, FakeContext() if ctx is None else ctx)


class Plugged:
    """A connector at work, in a small server of its own. See :func:`plug`."""

    def __init__(self, connector: Any, settings: dict[str, Any]) -> None:
        import shutil
        import tempfile
        import threading
        import weakref

        from .app import Hallway
        from .kit.item import snake_case

        home = tempfile.mkdtemp(prefix="hallway-")
        self._remove = weakref.finalize(self, shutil.rmtree, home, ignore_errors=True)
        self._app = app = Hallway("test", home=home, governor=False, calls_per_minute=0)
        cls = connector if isinstance(connector, type) else type(connector)
        #: The class ``MyLamp`` is plugged in as ``my_lamp``.
        self.name = snake_case(cls.__name__)
        #: The object itself, for anything else.
        self.connector = app.connectors.plug(self.name, connector, **settings)
        self._client = app.client()
        #: Everything that has happened so far.
        self.events: list[Event] = []
        self._returned: set[int] = set()
        self._cond = threading.Condition()
        app.events.listen(self._heard)

    def _heard(self, event: Event) -> None:
        with self._cond:
            self.events.append(event)
            self._cond.notify_all()

    def __enter__(self) -> Plugged:
        plug = self.connector._plug
        assert plug is not None
        self._app.start()
        try:
            self._client.connect()
            plug.enter(is_patient=True)
        except BaseException:
            self.__exit__()
            raise
        plug.leave()
        return self

    def __exit__(self, *_: object) -> None:
        self._client.close()
        self._app.stop()
        self._remove()

    def run(self, tool: str, /, **arguments: Any) -> Outcome:
        """Call a tool. The name of the connector in front of its name may be missing."""
        from .connectors.manager import full_name

        return Outcome(self._client.call_tool(full_name(self.name, tool), arguments))

    def read(self, uri: str) -> Reading:
        """Read a resource, such as ``state``, which is short for ``my-lamp://state``."""
        from .connectors.manager import full_address

        return Reading(self._client.read_resource(full_address(self.name, uri)))

    def emit(self, event: str, /, **data: Any) -> None:
        """Say that something has happened elsewhere, and wait for handlers of it."""
        self._app.events.emit(event, data)
        self._app.events.wait(5.0)

    def wait_for(self, event: str, /, seconds: float = 5.0) -> Event:
        """The next event with this name, such as ``pressed``, which every call returns once.

        Raises :class:`AssertionError` if there is none in time.
        """
        name = event if "." in event else f"{self.name}.{event}"

        def find() -> Event | None:
            new = (each for each in self.events if each.id not in self._returned)
            return next((each for each in new if each.name == name), None)

        with self._cond:
            found = self._cond.wait_for(find, seconds)
            if found is None:
                others = ", ".join(dict.fromkeys(each.name for each in self.events))
                raise AssertionError(
                    f"there was no {name} within {seconds} seconds, only: {others or 'nothing'}"
                )
            self._returned.add(found.id)
            return found


def plug(connector: Any, /, **settings: Any) -> Plugged:
    """Try a connector out, in a small server of its own, which ``with`` starts and ends::

        with plug(MyLamp, address="127.0.0.1:5000") as lamp:
            self.assertEqual(lamp.run("switch", on=True).text, "It is on.")

    ``connector`` is the class or an object of it. Raises :class:`ConfigError` if a
    setting is wrong. ``with`` raises :class:`ToolError` if it cannot be opened.
    """
    return Plugged(connector, settings)


def load(path: str) -> Any:
    """Import a plugin or a connector from its file, or read a prompt from a text file.

    A plugin runs without a sandbox here.
    """
    import sys

    from .kit.loader import load_module, module_name

    path = os.path.abspath(expand_path(path))
    if path.endswith(".md"):
        from .prompts.files import read_prompt

        return read_prompt(path)
    folder = os.path.dirname(path)
    if folder not in sys.path:
        sys.path.append(folder)  # for files that it shares with others
    return load_module(path, module_name(path))
