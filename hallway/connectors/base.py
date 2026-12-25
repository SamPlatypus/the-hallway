"""What all connectors have in common. See :class:`Connector`."""

from __future__ import annotations

import os

from .. import log
from ..errors import ConfigError, HallwayError, NotFound
from ..kit.coroutines import must_not_wait
from ..kit.item import MARK, Item, items_of
from ..server.cancel import CancelToken

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Iterable
    from typing import Any

    from ..kit.hints import Parameters
    from ..server.core import Server
    from .manager import Plug


class Connector:
    """Plugs something into the server: a device, a service, another program.

    Derive from it, put the file into the folder ``connectors`` of the home, and
    plug it in with ``hallway plug``::

        class Lamp(Connector):
            \"\"\"The lamp in my room.\"\"\"

            address: Annotated[str, Field("Where it is in the network")]
            key: str = ""

            def open(self) -> None:
                self._lamp = lamps.connect(self.address, self.key)

            @tool
            def switch(self, on: bool) -> str:
                \"\"\"Turns the lamp on or off.\"\"\"
                self._lamp.switch(on)
                return "It is on." if on else "It is off."

            def watch(self) -> None:
                for state in self._lamp.changes():
                    self.emit("changed", on=state.on)

            def close(self) -> None:
                self._lamp.close()

    Attributes with a type hint are its settings, which are checked. Those without
    a value have to be set. Methods marked with ``@tool``, ``@resource``,
    ``@prompt`` and ``@on`` are what it offers. They get the name of the connector
    in front, so a second lamp can be plugged in under another name.

    :meth:`open` runs before the first use, so a lamp without power does not keep
    the server from starting. If it fails, whoever has called a tool is told why,
    and the next call tries again.

    Any of these methods may be ``async``. They share one event loop, so a tool can
    use what :meth:`open` has opened.

    All of this happens in the process of the server, because a connection has to
    stay open between two calls. So a connector is not isolated, unlike a plugin.
    """

    #: Hides a class from ``hallway plug`` that only serves as a base.
    abstract = True

    #: What it is called in the settings. Known when :meth:`open` runs.
    name: str = ""
    #: Seconds until a call of one of its tools is ended. The setting ``timeout``
    #: takes the place of it.
    timeout: float | None = 30.0
    #: Its tools and so on have a time limit themselves.
    limits_itself: bool = False
    #: The names of tools that are only offered if the settings name them, in ``also``
    #: or ``tools``.
    optional: tuple[str, ...] = ()
    #: Whether :meth:`watch` has something to do. May depend on the settings.
    watches: bool = True
    #: The names of the events that it sends. Only for people who want to use them.
    sends: tuple[str, ...] = ()
    #: Seconds until it is closed because nobody uses it. None keeps it open.
    idle_seconds: float | None = None
    #: Seconds that :meth:`open` may take before a caller is told to try later.
    start_seconds: float = 20.0

    def __init__(self, **settings: Any) -> None:
        self.__dict__.update(read_settings(type(self), settings))
        self.log = log.get(self.name or type(self).__name__.lower())
        #: Small facts to remember until the next start, along with the list of what
        #: it offers. Must be JSON.
        self.notes: dict[str, Any] = {}
        self._added: dict[tuple[str, str], Item] = {}
        self._end = CancelToken()
        self._plug: Plug | None = None
        self._folder = ""

    def __repr__(self) -> str:
        return f"<{type(self).__name__} {self.name or '(not plugged in)'}>"

    # -- to be written by whoever derives from it --------------------------

    def open(self) -> Any:
        """Connect to whatever it is. Runs before the first use, and may add more.

        What was offered with :meth:`add` is remembered. So next time, clients see
        it before the connection is open.
        """

    def watch(self) -> Any:
        """Wait for changes and :meth:`emit` events, for as long as the server runs.

        It has a thread of its own. If it fails, the connection is closed and
        opened again after a while. It may also return, and is then done.
        """

    def close(self) -> Any:
        """Disconnect. Also runs after :meth:`open` has failed, and errors do not matter."""

    def is_alive(self) -> bool:
        """Whether the connection still works, as far as is known without asking.

        If not, it is closed and opened again before the next use.
        """
        return True

    def is_needed(self) -> bool:
        """Whether it has to stay open, although nobody uses it right now."""
        return False

    def follow(self, uris: set[str]) -> Any:
        """Clients want to know when one of these resources changes, and no others.

        Call :meth:`updated` for them. The connection stays open until nobody is
        interested any more, which is when the set is empty.
        """

    def unlisted(self, uri: str) -> Item | None:
        """The resource with an address that is not in the list, if it has such ones."""
        return None

    def facts(self) -> dict[str, Any]:
        """What ``hallway status`` should show, such as the state of a connection."""
        return {}

    # -- to be used by whoever derives from it -----------------------------

    @property
    def data_dir(self) -> str:
        """A folder for its own files, which is created on first use."""
        if self._folder:
            os.makedirs(self._folder, mode=0o700, exist_ok=True)
        return self._folder

    @property
    def server(self) -> Server | None:
        """The server that it is plugged into."""
        return self._plug.server if self._plug is not None else None

    def add(self, *things: Any) -> None:
        """Offer more: functions, methods, items such as :class:`~hallway.Tool` objects.

        A function without a mark becomes a tool. During :meth:`open` everything has
        to be added that shall be there afterwards. Later, it adds to what is already
        there.
        """
        self._added.update(_by_key(things))
        self._changed()

    def remove(self, *names: str) -> None:
        """Withdraw what was added, by the names or addresses that it has here."""
        for key in [key for key in self._added if key[1] in names]:
            del self._added[key]
        self._changed()

    def offer(self, items: Iterable[Any]) -> None:
        """Take these instead of everything that was added before."""
        self._added = _by_key(items)
        self._changed()

    def _changed(self) -> None:
        if self._plug is not None:
            self._plug.changed()

    def emit(self, event: str, /, **data: Any) -> None:
        """Tell everybody that something has happened, see :mod:`hallway.events`.

        A name without a dot gets the one of the connector in front, so ``changed``
        becomes ``lamp.changed``.
        """
        if self._plug is None:
            raise HallwayError(f"{self!r} cannot send events before it is plugged in")
        self._plug.emit(event if "." in event else f"{self.name}.{event}", data)

    def updated(self, uri: str) -> None:
        """Tell the clients that have subscribed to one of its resources to read it again."""
        if self._plug is not None:
            self._plug.updated(uri)

    def lost(self, problem: str) -> None:
        """Say that the connection is broken. It is opened again when somebody needs it."""
        if self._plug is not None:
            self._plug.lost(problem)

    def shared_file(self, name: str, *, exact: bool = False) -> str:
        """The full path of a file that the server shares, such as ``notes/todo.md``.

        That is how a model gets to use files, but no others. If there is only one
        file with this name, its folder and its ending may be missing or wrong,
        unless the name has to be ``exact``. Raises :class:`~hallway.NotFound`.
        """
        locate = self._plug.manager.resources.locate if self._plug is not None else None
        if locate is None:
            raise NotFound(f"There is no {name}. This server does not share any files.")
        return locate(name, exact=exact)

    def wait(self, seconds: float | None = None) -> bool:
        """Pause in :meth:`watch`. Returns True if it is time to stop::

            while not self.wait(60):
                self.look()

        An ``async`` function is interrupted when it is time to stop, and pauses with
        ``await asyncio.sleep(60)``.
        """
        if must_not_wait():
            raise RuntimeError(
                "this would stop the event loop. In an async function, write: "
                "await asyncio.sleep(seconds)"
            )
        return self._end.wait(seconds)

    # -- what it offers ----------------------------------------------------

    def items(self) -> list[Item]:
        """The methods that are marked, in the order of their definition."""
        found: dict[str, None] = {}
        for cls in reversed(type(self).__mro__):
            found.update(dict.fromkeys(n for n, value in vars(cls).items() if hasattr(value, MARK)))
        return [item for name in found for item in items_of(getattr(self, name))]

    def added(self) -> list[Item]:
        return list(self._added.values())


def _by_key(things: Iterable[Any]) -> dict[tuple[str, str], Item]:
    from ..tools.tool import FunctionTool

    found = {}
    for thing in things:
        items = items_of(thing)
        if not items and callable(thing) and not isinstance(thing, type):
            items = [FunctionTool(thing)]
        if not items:
            raise TypeError(f"{thing!r} is neither a function nor something Hallway can use")
        for item in items:
            found[item.kind, item.key] = item
    return found


#: Methods and attributes that a setting cannot be called like.
_TAKEN = frozenset(name for name in dir(Connector) if not name.startswith("_")) | {"log", "notes"}


def settings_of(cls: type[Connector]) -> Parameters:
    """What can be set for a kind of connector, as a schema and with converters."""
    known = cls.__dict__.get("_settings")
    if known is None:
        known = cls._settings = _analyse(cls)  # type: ignore[attr-defined]
    found: Parameters = known
    return found


def _analyse(cls: type[Connector]) -> Parameters:
    import typing

    from ..kit.hints import HintError, fields

    derived = [each for each in cls.__mro__ if issubclass(each, Connector) and each != Connector]
    try:
        hints = typing.get_type_hints(cls, include_extras=True)
    except NameError as exc:
        raise HintError(
            f"{cls.__name__}: a type hint uses a name that is not defined ({exc}). "
            "If it is imported for type checkers only, import it normally."
        ) from None
    wanted = {}
    for each in reversed(derived):
        for name in getattr(each, "__annotations__", ()):
            hint = hints[name]
            if name.startswith("_") or typing.ClassVar in (hint, typing.get_origin(hint)):
                continue
            if name not in _TAKEN:
                wanted[name] = hint
                continue
            # Such as "timeout: float = 5", which gives a known attribute another value.
            has_value = any(name in vars(other) for other in derived)
            if not has_value or callable(getattr(Connector, name, None)):
                raise HintError(f"{cls.__name__}: a setting cannot be called {name}")
    defaults = {name: getattr(cls, name) for name in wanted if hasattr(cls, name)}
    return fields(wanted, defaults, {}, what=f"{cls.__name__}: the setting")


def read_settings(cls: type[Connector], given: dict[str, Any]) -> dict[str, Any]:
    """Check settings and convert them. Raises :class:`ConfigError`."""
    from ..registry.schema import Schema
    from ..tools.repair import repair

    accepted = settings_of(cls)
    schema = accepted.schema
    properties = schema.get("properties", {})
    for name in given:
        if name not in properties:
            raise ConfigError(unknown_setting(cls, name))
    for name in schema.get("required", ()):
        if name not in given:
            text = properties[name].get("description")
            raise ConfigError(f"{name} is missing" + (f": {text}" if text else ""))
    checker = Schema(schema)
    problems = checker.problems(given)
    if problems:
        given = repair(given, schema)
        problems = checker.problems(given)
    if problems:
        raise ConfigError("; ".join(str(problem) for problem in problems))
    try:
        values = accepted.convert(given)
    except (ValueError, HallwayError) as exc:
        raise ConfigError(str(exc)) from exc
    # Nobody else should change a list that belongs to the class.
    for name in properties:
        default = getattr(cls, name, None)
        if name not in values and isinstance(default, (list, dict, set)):
            values[name] = default.copy()
    return values


def unknown_setting(cls: type[Connector], name: str) -> str:
    """Says what can be set instead."""
    from ..prompts.filters import similar

    known = list(settings_of(cls).schema.get("properties", ()))
    hint = similar(name, known)
    if not hint and known:
        hint = f". There are: {', '.join(known)}"
    return f"there is no setting {name}{hint}"
