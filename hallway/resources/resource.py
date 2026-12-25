"""How a resource is written: a decorated function, or a class."""

from __future__ import annotations

from ..errors import NotFound
from ..kit.item import Item, mark, snake_case

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable, Iterable
    from typing import Any, TypeVar

    from ..kit.choices import Choices
    from ..kit.context import Context
    from ..kit.hints import Parameters
    from ..protocol.uri_template import Template

    Function = TypeVar("Function", bound=Callable[..., Any])

#: More resources than this are not listed for one template.
MAX_LISTED = 1000


class Resource(Item):
    """Base class of all resources.

    A resource is data with an address. The address may contain variables, and
    then stands for many resources::

        class Note(Resource):
            \"\"\"One of my notes.\"\"\"

            uri = "notes://{name}"

            def read(self, name: str) -> str:
                return load(name)

            def index(self) -> list[str]:
                return all_names()

    What takes the place of a variable is checked and converted like the
    arguments of a tool.
    """

    work = "read"

    #: The address: ``notes://today``, or a template such as ``notes://{name}``.
    uri: str = ""
    #: Defaults to the name of the class, ``note``.
    name: str = ""
    #: A name for people.
    title: str | None = None
    #: What it contains. Defaults to the docstring.
    description: str | None = None
    #: The type of the data. Usually it follows from the type hint.
    mime_type: str | None = None
    #: In bytes, if it is known in advance.
    size: int | None = None
    #: Who it is for: ``"user"``, ``"assistant"`` or both.
    audience: str | list[str] | None = None
    #: How important it is, from 0 to 1.
    priority: float | None = None
    icons: list[dict[str, Any]] | None = None
    meta: dict[str, Any] | None = None
    #: Seconds until reading is ended. The server has a default.
    timeout: float | None = None
    #: For how many seconds clients may use what they have read once.
    fresh: float = 0.0
    #: Files or folders. If one of them changes, clients that have subscribed to
    #: the resource are told. May contain the variables of the address:
    #: ``"~/notes/{name}.txt"``.
    watch: str | list[str] | None = None
    #: What to suggest for a variable: a list, or a function that returns one.
    choices: Choices | None = None
    #: Returns what the template stands for, so that clients can list it: the
    #: values of the variable, dicts if there are several, or :class:`Link`
    #: objects with more details.
    index: Callable[..., Iterable[Any]] | None = None
    #: Refuse values such as ``../secret``, which could lead out of a folder.
    check_paths: bool = True
    #: There is a tool that reads the same. Otherwise, the server offers one for
    #: clients that only know tools.
    has_tool: bool = False

    #: The function that returns the data. It may be ``async``.
    read: Callable[..., Any]

    def __init__(self) -> None:
        from ..protocol.uri import normalize

        if not hasattr(self, "read"):
            raise TypeError(f"{type(self).__name__} needs a method named read")
        if not self.uri:
            raise TypeError(f'{type(self).__name__} needs an address, such as uri = "notes://all"')
        self.name = self.name or snake_case(type(self).__name__)
        self.kind = "template" if "{" in self.uri else "resource"
        if self.kind == "resource":
            self.uri = normalize(self.uri)
        self._analysis: tuple[Template, Parameters, str | None] | None = None

    @property
    def key(self) -> str:
        return self.uri

    def __repr__(self) -> str:
        return f"<{self.kind} {self.uri}>"

    # -- what clients and the server are told ----------------------------

    def definition(self) -> dict[str, Any]:
        _, _, mime_type = self._analyse()
        audience = [self.audience] if isinstance(self.audience, str) else self.audience
        annotations = {"audience": audience, "priority": self.priority}
        fields = {
            "uri" if self.kind == "resource" else "uriTemplate": self.uri,
            "name": self.name,
            "title": self.title,
            "description": self.description or self._documentation()[0] or None,
            "mimeType": mime_type,
            "size": self.size,
            "icons": self.icons,
            "annotations": {k: v for k, v in annotations.items() if v is not None} or None,
            "_meta": self.meta,
        }
        return {key: value for key, value in fields.items() if value is not None}

    def extra(self) -> dict[str, Any]:
        from ..kit import choices

        template, parameters, _ = self._analyse()
        facts: dict[str, Any] = {"fresh": round(self.fresh * 1000)}
        if self.timeout is not None:
            facts["timeout"] = self.timeout
        if self.watch:
            facts["watch"] = [self.watch] if isinstance(self.watch, str) else list(self.watch)
        if self.kind == "template":
            facts["arguments"] = parameters.schema
            given = dict(self.choices or {})
            if self.index is not None:
                facts["index"] = True
                for name in template.names:
                    known = "enum" in parameters.schema["properties"].get(name, {})
                    if name not in template.optional and not known:
                        given.setdefault(name, self.index)
            facts.update(choices.describe(given, template.names, repr(self)))
            if not self.check_paths:
                facts["any_text"] = True
        if self.has_tool:
            facts["has_tool"] = True
        return facts

    def _documentation(self) -> tuple[str, dict[str, str]]:
        from ..kit.docstring import parse

        # A class without a docstring would inherit the one of Resource.
        own, details = parse(type(self).__dict__.get("__doc__"))
        text, more = parse(self.read.__doc__)
        return own or text, {**details, **more}

    def _analyse(self) -> tuple[Template, Parameters, str | None]:
        if self._analysis is None:
            from ..kit import hints
            from ..protocol.uri_template import Template

            template = Template(self.uri)
            template.compile()
            parameters = hints.parameters(self.read, self._documentation()[1])
            _compare(template, parameters.schema, self.uri)
            mime_type = self.mime_type or hints.media_type(self.read)
            self._analysis = template, parameters, mime_type
        return self._analysis

    # -- running ---------------------------------------------------------

    def handle(self, params: dict[str, Any], context: Context) -> dict[str, Any]:
        """Call :meth:`read` with checked values and convert what it returns."""
        from ..kit.content import contents

        _, parameters, mime_type = self._analyse()
        uri = params["uri"]
        try:
            arguments = parameters.convert(params.get("arguments") or {})
        except ValueError as exc:  # such as a 13th month
            raise NotFound(f"There is no {uri}: {exc}") from exc
        if parameters.context is not None:
            arguments[parameters.context] = context
        try:
            value = context._link.finish(self.read(**arguments))
        except FileNotFoundError as exc:
            raise NotFound(f"There is no {uri}") from exc
        if value is None:
            raise NotFound(f"There is no {uri}")
        return {"contents": contents(value, uri, mime_type)}

    def complete(self, params: dict[str, Any], context: Context) -> dict[str, Any]:
        from ..kit import choices

        name = params["argument"]
        function = (self.choices or {}).get(name)
        if callable(function):
            return choices.ask(function, params, context)
        if self.index is None:
            return {"values": [], "ranked": True}
        # Whatever is listed can also be suggested, if it fits what is known.
        template = self._analyse()[0]
        known = {key: value for key, value in params["arguments"].items() if key != name}
        found: dict[str, None] = {}
        for item in _call_index(self.index, context):
            values = _values(item, template)
            if name in values and all(str(values.get(key, "")) == known[key] for key in known):
                found[str(values[name])] = None
                if len(found) == choices.MAX_VALUES:
                    break
        return {"values": list(found), "ranked": False}

    def enumerate(self, params: dict[str, Any], context: Context) -> dict[str, Any]:
        """Ask :attr:`index` for everything there is. It comes in one piece."""
        if self.index is None:
            return {"resources": []}
        template, _, mime_type = self._analyse()
        found = []
        for item in _call_index(self.index, context):
            found.append(_listed(item, template, mime_type))
            if len(found) == MAX_LISTED:
                break
        return {"resources": found}


def _call_index(index: Callable[..., Iterable[Any]], context: Context) -> Iterable[Any]:
    from ..kit.hints import names_of

    names, _ = names_of(index)
    values: Iterable[Any] | None = index(**({"ctx": context} if "ctx" in names else {}))
    return context._link.finish(values) or ()


def _values(item: Any, template: Template) -> dict[str, Any]:
    """The values of the variables for something that an index returned."""
    from ..kit.content import Link

    if isinstance(item, Link):
        return template.match(str(item.fields["uri"])) or {}
    return item if isinstance(item, dict) else {template.names[0]: item}


def _listed(item: Any, template: Template, mime_type: str | None) -> dict[str, Any]:
    """The definition of one resource that belongs to a template."""
    from ..kit.content import Link

    if isinstance(item, Link):
        found: dict[str, Any] = {k: v for k, v in item.fields.items() if v is not None}
        if item.annotations:
            found["annotations"] = item.annotations
        return found
    values = _values(item, template)
    texts = ["/".join(map(str, v)) if isinstance(v, list) else str(v) for v in values.values()]
    uri = template.expand(values)
    found = {"uri": uri, "name": "/".join(texts) or uri}
    if mime_type is not None:
        found["mimeType"] = mime_type
    return found


def _compare(template: Template, schema: dict[str, Any], uri: str) -> None:
    """Make sure that the variables are the parameters."""
    properties = schema.get("properties", {})
    for name in properties:
        if name not in template.names:
            hint = f"write {{{name}}} into the address" if template.names else "it has no variables"
            raise TypeError(f"the parameter {name} does not appear in {uri}; {hint}")
    for name in template.names:
        if name not in properties and schema.get("additionalProperties") is False:
            raise TypeError(f"the function has no parameter for {{{name}}} in {uri}")
        if name in template.optional and name in schema.get("required", ()):
            raise TypeError(f"{name} can be left out in {uri}, so the parameter needs a default")


class FunctionResource(Resource):
    """A resource made from a function. Usually created with :func:`resource`."""

    abstract = True

    def __init__(self, uri: str, function: Callable[..., Any], **options: Any) -> None:
        self.uri = uri
        self.read = function
        for name, value in options.items():
            if name not in Resource.__annotations__ or name in ("uri", "read"):
                raise TypeError(f"resource() has no option {name!r}")
            setattr(self, name, value)
        name = getattr(function, "__name__", "")
        self.name = self.name or (name if name.isidentifier() else uri)
        super().__init__()

    def _documentation(self) -> tuple[str, dict[str, str]]:
        from ..kit.docstring import parse

        return parse(self.read.__doc__)


if TYPE_CHECKING:

    def resource(
        uri: str,
        /,
        *,
        name: str = "",
        title: str | None = None,
        description: str | None = None,
        mime_type: str | None = None,
        size: int | None = None,
        audience: str | list[str] | None = None,
        priority: float | None = None,
        icons: list[dict[str, Any]] | None = None,
        meta: dict[str, Any] | None = None,
        timeout: float | None = None,
        fresh: float = 0.0,
        watch: str | list[str] | None = None,
        choices: Choices | None = None,
        index: Callable[..., Iterable[Any]] | None = None,
        check_paths: bool = True,
        has_tool: bool = False,
    ) -> Callable[[Function], Function]: ...

else:

    def resource(uri, /, **options):
        """Make what a function returns available as a resource::

            @resource("notes://{name}", index=all_names)
            def note(name: str) -> str:
                \"\"\"One of my notes.\"\"\"
                return (FOLDER / f"{name}.txt").read_text()

        The options are the attributes of :class:`Resource`. The function itself
        does not change and can still be called as before.
        """
        if not isinstance(uri, str):
            raise TypeError('resource() needs an address, such as @resource("notes://today")')

        def decorate(function):
            mark(function, FunctionResource(uri, function, **options))
            return function

        return decorate
