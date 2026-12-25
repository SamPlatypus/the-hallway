"""What tools, resources and prompts have in common."""

from __future__ import annotations

from ..errors import ToolError

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable
    from types import ModuleType
    from typing import Any

    from .context import Context

#: Where decorators leave their mark on a function.
MARK = "__hallway__"


class Item:
    """Something a plugin or an application offers."""

    kind = ""
    #: The attribute with the function that does the work.
    work = "run"

    @property
    def key(self) -> str:
        """Identifies the item among those of its kind."""
        raise NotImplementedError

    def definition(self) -> dict[str, Any]:
        """What clients are told, in the form of the latest protocol version."""
        raise NotImplementedError

    def extra(self) -> dict[str, Any]:
        """What the server needs to know but clients do not. Must be JSON."""
        return {}

    # Whatever a server may ask an item for is one of the following. All of them
    # take and return JSON, because they may run in another process.

    def handle(self, params: dict[str, Any], context: Context) -> dict[str, Any]:
        """Do the work and return a result in the form of the protocol."""
        raise NotImplementedError

    def complete(self, params: dict[str, Any], context: Context) -> dict[str, Any]:
        """Suggest values for an argument: ``{"values": [...], "ranked": bool}``.

        ``params`` are the name of the ``argument``, the ``value`` that was typed
        so far, and the other ``arguments`` that are known already.
        """
        raise NotImplementedError

    def enumerate(self, params: dict[str, Any], context: Context) -> dict[str, Any]:
        """List what a template stands for: ``{"resources": [...], "next": ...}``.

        ``params`` are the ``size`` of the page and what ``next`` was before, as
        ``after``.
        """
        raise NotImplementedError

    def bound(self, method: Any) -> Item:
        """The same for one object, if the function was decorated inside a class."""
        owner = method.__self__
        copy: Any = object.__new__(type(self))
        copy.__dict__.update(self.__dict__, _analysis=None)
        setattr(copy, self.work, method)
        # What to suggest may come from a method as well.
        if callable(getattr(self, "index", None)):
            copy.index = _bind(copy.index, owner)
        if getattr(self, "choices", None):
            copy.choices = {name: _bind(value, owner) for name, value in copy.choices.items()}
        bound: Item = copy
        return bound


def _bind(function: Any, owner: Any) -> Any:
    code = getattr(function, "__code__", None)
    takes_owner = code is not None and code.co_varnames[: code.co_argcount][:1] == ("self",)
    return function.__get__(owner) if takes_owner else function


def mark(function: Any, item: Item) -> None:
    """Attach an item to a function, which stays an ordinary function."""
    others = (o for o in getattr(function, MARK, ()) if (o.kind, o.key) != (item.kind, item.key))
    setattr(function, MARK, (*others, item))


def items_of(thing: Any) -> list[Item]:
    """The items that something stands for: an item, a class, a function or a method."""
    if isinstance(thing, Item):
        return [thing]
    if isinstance(thing, type) and issubclass(thing, Item):
        return [thing()]
    items = list(getattr(thing, MARK, ()))
    if items and getattr(thing, "__self__", None) is not None:
        return [item.bound(thing) for item in items]
    return items


def describe(item: Item) -> dict[str, Any]:
    """All that the server has to know about an item, as JSON."""
    try:
        definition = item.definition()
    except Exception as exc:
        raise ToolError(f"{item.kind} {item.key}: {exc}") from exc
    return {"kind": item.kind, "definition": definition, "extra": item.extra()}


def collect(module: ModuleType) -> list[Item]:
    """Everything that a module offers, in the order of its definition.

    That is what is visible in it and does not start with an underscore. It may
    also be imported from elsewhere, except for classes, because those are
    usually imported in order to derive from them. ``abstract = True`` hides a
    class that only serves as a base.
    """
    found: list[Item] = []
    classes: list[Callable[[], Item]] = []
    for name, thing in list(vars(module).items()):
        if name.startswith("_"):
            continue
        if isinstance(thing, type):
            own = thing.__module__ == module.__name__
            if own and issubclass(thing, Item) and not vars(thing).get("abstract", False):
                classes.append(thing)
        else:
            found += [item for item in items_of(thing) if item not in found]
    # A class stands for itself unless the module has made an object of it.
    made = {type(item) for item in found}
    return found + [cls() for cls in classes if cls not in made]


def finish(value: Any) -> Any:
    """What a function returned. Waits for it if the function was ``async``.

    This is for a function on its own. Those of a server share a loop, so whoever
    has a context uses the ``finish`` of that.
    """
    if not hasattr(value, "__await__"):
        return value
    import asyncio

    async def wait() -> Any:
        return await value

    return asyncio.run(wait())


def snake_case(name: str) -> str:
    """Turn ``WordCount`` into ``word_count``."""
    letters = []
    for index, letter in enumerate(name):
        # "HTTPStatus" becomes "http_status", not "h_t_t_p_status".
        starts_word = letter.isupper() and index > 0
        inside = starts_word and name[index - 1].isupper()
        if starts_word and (not inside or name[index + 1 : index + 2].islower()):
            letters.append("_")
        letters.append(letter.lower())
    return "".join(letters)
