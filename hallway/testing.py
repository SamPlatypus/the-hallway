"""Trying out tools and resources in tests, without a server, a client or a model.

::

    from hallway.testing import FakeContext, load, read, run

    plugin = load("~/.hallway/plugins/greet.py")

    class GreetTest(unittest.TestCase):
        def test_asks_for_the_name(self):
            ctx = FakeContext(answers=[{"name": "Ada"}])
            result = run(plugin.greet, ctx=ctx)
            self.assertEqual(result.text, "Hello Ada!")
            self.assertEqual(ctx.questions, ["What is your name?"])

        def test_there_is_a_note_for_today(self):
            self.assertIn("milk", read(plugin.note, "notes://today").text)
"""

from __future__ import annotations

import os

from .errors import ToolError
from .kit.context import Context, ContextLink

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Iterable
    from types import ModuleType
    from typing import Any


class Outcome:
    """What a client would receive."""

    def __init__(self, result: dict[str, Any]) -> None:
        #: The complete result, in the form of the protocol.
        self.result = result

    @property
    def text(self) -> str:
        """All text in the result: what a model would read."""
        return "\n".join(
            block["text"] for block in self.result["content"] if block["type"] == "text"
        )

    @property
    def data(self) -> Any:
        """The structured data, if the tool returns any."""
        return self.result.get("structuredContent")

    @property
    def is_error(self) -> bool:
        return bool(self.result.get("isError"))

    def __repr__(self) -> str:
        return f"<Outcome {'error ' if self.is_error else ''}{self.text!r}>"


class FakeContext(Context):
    """Plays the part of the client and the user.

    ``answers`` are what the user answers, one after the other: a dict with the
    values of a form, True to confirm, or None to decline. ``samples`` are the
    texts that the client's language model produces.
    """

    def __init__(
        self,
        *,
        answers: Iterable[dict[str, Any] | bool | None] | None = None,
        samples: Iterable[str] | None = None,
        roots: Iterable[dict[str, Any]] | None = None,
        data_dir: str | None = None,
        client: str = "test",
    ) -> None:
        self._fake = _FakeLink(answers, samples, roots, data_dir)
        self._fake.client = client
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


class _FakeLink(ContextLink):
    def __init__(
        self,
        answers: Iterable[dict[str, Any] | bool | None] | None,
        samples: Iterable[str] | None,
        roots: Iterable[dict[str, Any]] | None,
        data_dir: str | None,
    ) -> None:
        offered = {"elicitation": answers, "sampling": samples, "roots": roots}
        self.abilities = frozenset(name for name, given in offered.items() if given is not None)
        self._answers = list(answers or ())
        self._samples = list(samples or ())
        self._roots = list(roots or ())
        self._data_dir = data_dir
        self.questions: list[str] = []
        self.prompts: list[str] = []
        self.messages: list[Any] = []
        self.steps: list[tuple[float, float | None, str | None]] = []
        self.updates: list[str] = []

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
    return Outcome(finish(result, LATEST_MODERN, 1 << 30))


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


def load(path: str) -> ModuleType:
    """Import a plugin from its file. It runs without a sandbox here."""
    import sys

    from .kit.loader import load_module, module_name

    path = os.path.abspath(os.path.expanduser(path))
    folder = os.path.dirname(path)
    if folder not in sys.path:
        sys.path.append(folder)  # for files that it shares with others
    return load_module(path, module_name(path))
