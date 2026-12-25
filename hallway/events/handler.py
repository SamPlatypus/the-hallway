"""How a function says which events it wants."""

from __future__ import annotations

from ..errors import ToolError
from ..kit.item import Item, items_of, mark
from .event import Event, check_pattern, matches

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable
    from typing import Any, TypeVar

    from ..kit.context import Context
    from ..kit.hints import Parameters
    from ..registry.registry import Entry

    Function = TypeVar("Function", bound=Callable[..., Any])

KIND = "handler"
#: Whoever was not running for longer is not told any more. Usually it would do
#: more harm than good to switch on the light an hour later.
MAX_AGE_SECONDS = 3600.0
_PLUGIN = "hallway_plugin_"


class Handler(Item):
    """A function that is called when something happens. See :func:`on`."""

    kind = KIND
    abstract = True

    def __init__(
        self,
        function: Callable[..., Any],
        events: tuple[str, ...],
        *,
        name: str = "",
        description: str | None = None,
        timeout: float | None = None,
        max_age: float | None = MAX_AGE_SECONDS,
    ) -> None:
        if not events:
            raise TypeError('say which events, such as @on("lamp.*")')
        self.run = function
        self.events = tuple(check_pattern(pattern) for pattern in events)
        #: Under this name it is remembered what it has dealt with.
        self.name = name or _name_of(function)
        self.description = description
        self.timeout = timeout
        self.max_age = max_age
        self._analysis: Parameters | None = None

    @property
    def key(self) -> str:
        return self.name

    def __repr__(self) -> str:
        return f"<handler {self.name} for {', '.join(self.events)}>"

    def _parameters(self) -> Parameters:
        if self._analysis is None:
            from ..kit.hints import parameters

            self._analysis = parameters(self.run, {}, has_event=True)
        return self._analysis

    def definition(self) -> dict[str, Any]:
        from ..kit.docstring import parse

        text = self.description or parse(self.run.__doc__)[0]
        found: dict[str, Any] = {"name": self.name, "events": list(self.events)}
        if text:
            found["description"] = text
        return {**found, "inputSchema": self._parameters().schema}

    def extra(self) -> dict[str, Any]:
        found: dict[str, Any] = {"max_age": self.max_age}
        if self.timeout is not None:
            found["timeout"] = self.timeout
        return found

    def handle(self, params: dict[str, Any], context: Context) -> dict[str, Any]:
        """Call the function. ``params`` are the packed event and the checked arguments."""
        parameters = self._parameters()
        try:
            arguments = parameters.convert(params["arguments"])
        except ValueError as exc:
            raise ToolError(f"The data of the event cannot be used: {exc}") from exc
        if parameters.context is not None:
            arguments[parameters.context] = context
        if parameters.event is not None:
            arguments[parameters.event] = Event(*params["event"])
        context._link.finish(self.run(**arguments))
        return {}


def on(
    *events: str,
    name: str = "",
    description: str | None = None,
    timeout: float | None = None,
    max_age: float | None = MAX_AGE_SECONDS,
) -> Callable[[Function], Function]:
    """Call a function whenever something happens::

        @on("battery.low")
        def warn(percent: int, ctx) -> None:
            ctx.call("notify", text=f"Only {percent} % left")

    ``events`` are names, and a ``*`` in them stands for any text. The parameters
    of the function are taken from the data of the event, by their names. ``event``
    is the :class:`Event` itself and ``ctx`` is the :class:`~hallway.Context`, as in
    a tool.

    It is called once for each event, one after the other, and also for what has
    happened while no server was running. ``max_age`` is how many seconds that may
    be ago, or None for any time. ``timeout`` is how many seconds it may take, and
    under its ``name`` a server remembers what it has dealt with.
    """

    def decorate(function: Function) -> Function:
        # A second @on adds more events.
        earlier = [item.events for item in items_of(function) if isinstance(item, Handler)]
        wanted = tuple(dict.fromkeys(event for each in (events, *earlier) for event in each))
        handler = Handler(
            function, wanted, name=name, description=description, timeout=timeout, max_age=max_age
        )
        mark(function, handler)
        return function

    return decorate


def params_for(entry: Entry, event: Event) -> dict[str, Any]:
    """What :meth:`Handler.handle` gets for an event, after checking it.

    Raises :class:`ToolError` if the data are not what the function needs. It need
    not know everything that comes with an event.
    """
    from ..tools.checks import check_arguments

    if not matches(entry.definition["events"], event.name):
        raise ToolError(f"{entry.key} is not for {event.name}")
    schema = entry.definition["inputSchema"]
    data = event.data
    if schema.get("additionalProperties") is False:
        data = {name: data[name] for name in schema.get("properties", ()) if name in data}
    checked = check_arguments(entry, data, what=f"The data of {event.name}")
    return {"event": event.pack(), "arguments": checked}


def _name_of(function: Callable[..., Any]) -> str:
    """The name of the function, with that of its file, because others have functions too."""
    module = getattr(function, "__module__", None) or ""
    module = module.rpartition(".")[2].removeprefix(_PLUGIN)
    own = getattr(function, "__name__", "handler")
    return own if module in ("", "__main__") else f"{module}.{own}"
