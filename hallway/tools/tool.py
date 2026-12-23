"""How a tool is written: a decorated function, or a class."""

from __future__ import annotations

from ..errors import ToolError
from ..kit.item import Item, mark

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from typing import Any, TypeVar, overload

    from ..kit.context import Context
    from ..kit.hints import Parameters

    Function = TypeVar("Function", bound=Callable[..., Any])


class Tool(Item):
    """Base class of all tools.

    Derive from it if a function is not enough, for example to share code
    between tools or to write a schema by hand::

        class WordCount(Tool):
            \"\"\"Counts the words of a text.\"\"\"

            read_only = True

            def run(self, text: str) -> int:
                return len(text.split())

    The type hints of :meth:`run` become the input schema. Arguments are checked
    against it before ``run`` is called.
    """

    kind = "tool"

    #: What the model calls it. Defaults to the name of the class, ``word_count``.
    name: str = ""
    #: A name for people.
    title: str | None = None
    #: What the model reads. Defaults to the docstring.
    description: str | None = None
    #: The tool changes nothing.
    read_only: bool | None = None
    #: The tool may delete or overwrite something. Clients assume so unless
    #: they are told otherwise.
    destructive: bool | None = None
    #: Calling it twice has the same effect as calling it once.
    idempotent: bool | None = None
    #: The tool deals with the world outside, such as websites.
    open_world: bool | None = None
    #: Seconds until the call is ended. The server has a default.
    timeout: float | None = None
    #: JSON Schemas. Without them, they follow from the type hints.
    input_schema: dict[str, Any] | None = None
    output_schema: dict[str, Any] | None = None
    icons: list[dict[str, Any]] | None = None
    meta: dict[str, Any] | None = None

    #: The function that does the work. It may be ``async``.
    run: Callable[..., Any]

    def __init__(self) -> None:
        if not hasattr(self, "run"):
            raise TypeError(f"{type(self).__name__} needs a method named run")
        self.name = self.name or _snake_case(type(self).__name__)
        self._analysis: tuple[Parameters, dict[str, Any] | None] | None = None

    @property
    def key(self) -> str:
        return self.name

    def __repr__(self) -> str:
        return f"<tool {self.name}>"

    # -- what clients and the server are told ----------------------------

    def definition(self) -> dict[str, Any]:
        parameters, output = self._analyse()
        hints = {
            "readOnlyHint": self.read_only,
            "destructiveHint": self.destructive,
            "idempotentHint": self.idempotent,
            "openWorldHint": self.open_world,
        }
        fields = {
            "name": self.name,
            "title": self.title,
            "description": self.description or self._documentation()[0] or None,
            "icons": self.icons,
            "inputSchema": self.input_schema or parameters.schema,
            "outputSchema": output,
            "annotations": {key: hint for key, hint in hints.items() if hint is not None} or None,
            "_meta": self.meta,
        }
        return {key: value for key, value in fields.items() if value is not None}

    def extra(self) -> dict[str, Any]:
        return {} if self.timeout is None else {"timeout": self.timeout}

    def _documentation(self) -> tuple[str, dict[str, str]]:
        from ..kit.docstring import parse

        # A class without a docstring would inherit the one of Tool.
        own, details = parse(type(self).__dict__.get("__doc__"))
        text, more = parse(self.run.__doc__)
        return own or text, {**details, **more}

    def _analyse(self) -> tuple[Parameters, dict[str, Any] | None]:
        if self._analysis is None:
            from ..kit import hints

            parameters = hints.parameters(self.run, self._documentation()[1])
            output = self.output_schema or hints.result_schema(self.run)
            self._analysis = parameters, output
        return self._analysis

    # -- running ---------------------------------------------------------

    def handle(self, params: dict[str, Any], context: Context) -> dict[str, Any]:
        """Call :meth:`run` with checked arguments and convert what it returns."""
        from ..kit.content import to_result

        parameters, output = self._analyse()
        try:
            arguments = parameters.convert(params)
        except ValueError as exc:  # such as a 13th month
            raise ToolError(f"An argument cannot be used: {exc}") from exc
        if parameters.context is not None:
            arguments[parameters.context] = context
        value = self.run(**arguments)
        if hasattr(value, "__await__"):
            value = _wait_for(value)
        return to_result(value, structured=output is not None)


class FunctionTool(Tool):
    """A tool made from a function. Usually created with :func:`tool`."""

    abstract = True

    def __init__(self, function: Callable[..., Any], **options: Any) -> None:
        self.run = function
        for name, value in options.items():
            if name.startswith("_") or name not in Tool.__annotations__ or name == "run":
                raise TypeError(f"tool() has no option {name!r}")
            setattr(self, name, value)
        self.name = self.name or getattr(function, "__name__", "")
        super().__init__()

    def _documentation(self) -> tuple[str, dict[str, str]]:
        from ..kit.docstring import parse

        return parse(self.run.__doc__)


if TYPE_CHECKING:

    @overload
    def tool(function: Function, /) -> Function: ...
    @overload
    def tool(
        *,
        name: str = "",
        title: str | None = None,
        description: str | None = None,
        read_only: bool | None = None,
        destructive: bool | None = None,
        idempotent: bool | None = None,
        open_world: bool | None = None,
        timeout: float | None = None,
        input_schema: dict[str, Any] | None = None,
        output_schema: dict[str, Any] | None = None,
        icons: list[dict[str, Any]] | None = None,
        meta: dict[str, Any] | None = None,
    ) -> Callable[[Function], Function]: ...
    def tool(function: Any = None, /, **options: Any) -> Any: ...

else:

    def tool(function=None, /, **options):
        """Make a function available as a tool::

            @tool(read_only=True)
            def add(a: float, b: float) -> float:
                \"\"\"Adds two numbers.\"\"\"
                return a + b

        The options are the attributes of :class:`Tool`. The function itself
        does not change and can still be called as before.
        """

        def decorate(function):
            mark(function, FunctionTool(function, **options))
            return function

        return decorate if function is None else decorate(function)


def _snake_case(name: str) -> str:
    letters = []
    for index, letter in enumerate(name):
        # "HTTPStatus" becomes "http_status", not "h_t_t_p_status".
        starts_word = letter.isupper() and index > 0
        inside = starts_word and name[index - 1].isupper()
        if starts_word and (not inside or name[index + 1 : index + 2].islower()):
            letters.append("_")
        letters.append(letter.lower())
    return "".join(letters)


def _wait_for(value: Awaitable[Any]) -> Any:
    """Run an ``async`` tool to its end."""
    import asyncio

    async def wait() -> Any:
        return await value

    return asyncio.run(wait())
