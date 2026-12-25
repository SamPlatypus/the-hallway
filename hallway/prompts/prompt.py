"""How a prompt is written: a text with gaps, a decorated function, or a class."""

from __future__ import annotations

from ..errors import ToolError
from ..kit.item import Item, mark, snake_case

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from typing import Any, TypeVar, overload

    from ..kit.choices import Choices
    from ..kit.context import Context
    from ..kit.hints import Parameters
    from .template import Part, Template

    Function = TypeVar("Function", bound=Callable[..., Any])

#: What the header of a file, or ``arguments`` in Python, may say about each.
_DETAILS = ("description", "default", "choices", "required", "title")


# -- who says what -------------------------------------------------------


#: Longer lists of choices are only suggested, but not part of a description.
_MAX_NAMED = 8


class _Speaker:
    role = ""

    def __init__(self, *content: Any) -> None:
        """``content`` are texts, or objects such as :class:`Image`."""
        self.content = content

    def __repr__(self) -> str:
        return f"{type(self).__name__}({', '.join(map(repr, self.content))})"


class User(_Speaker):
    """Something that the user says."""

    role = "user"


class Assistant(_Speaker):
    """Something that the model has said, for example to show what is expected."""

    role = "assistant"


def to_messages(value: Any, role: str = "user") -> list[dict[str, Any]]:
    """What a function returned, as the ``messages`` of a ``GetPromptResult``."""
    from ..kit.content import blocks
    from ..kit.reply import Reply

    if value is None:
        raise ToolError("The prompt is empty.")
    if isinstance(value, _Speaker):
        return to_messages(list(value.content), value.role)
    if isinstance(value, Reply):
        if value.messages is not None:
            return value.messages
        if value.blocks and all(block["type"] in ("image", "audio") for block in value.blocks):
            return [{"role": role, "content": block} for block in value.blocks]
    if isinstance(value, dict) and value.keys() == {"role", "content"}:
        if isinstance(value["content"], dict) and "type" in value["content"]:
            return [value]
        return to_messages(value["content"], value["role"])
    if isinstance(value, (list, tuple)) or hasattr(value, "__next__"):
        return [message for item in value for message in to_messages(item, role)]
    return [{"role": role, "content": block} for block in blocks(value)]


# -- prompts -------------------------------------------------------------


class Prompt(Item):
    """Base class of all prompts.

    A prompt is a request to a language model that a person chooses, often from
    a menu, and may fill in::

        class Explain(Prompt):
            \"\"\"Explains something in simple words.\"\"\"

            choices = {"audience": ["a child", "an expert"]}

            def fill(self, topic: str, audience: str = "a child") -> str:
                return f"Explain {topic} to {audience}."

    The parameters of :meth:`fill` are the arguments of the prompt. They arrive
    as texts, and are checked and converted like those of a tool.
    """

    kind = "prompt"
    work = "fill"

    #: Defaults to the name of the class, ``explain``.
    name: str = ""
    #: A name for people.
    title: str | None = None
    #: What it is good for. Defaults to the docstring.
    description: str | None = None
    #: What to suggest for an argument: a list, or a function that returns one.
    choices: Choices | None = None
    #: Offer it as a tool as well. The model then decides when to follow it, and
    #: apps can use it that only know tools.
    tool: bool = False
    #: Seconds until filling it in is ended. The server has a default.
    timeout: float | None = None
    icons: list[dict[str, Any]] | None = None
    meta: dict[str, Any] | None = None

    #: Returns a text, or several with :class:`User` and :class:`Assistant`. It
    #: may be ``async``.
    fill: Callable[..., Any]

    def __init__(self) -> None:
        if not hasattr(self, "fill"):
            raise TypeError(f"{type(self).__name__} needs a method named fill")
        self.name = self.name or snake_case(type(self).__name__)
        self._analysis: Parameters | None = None

    @property
    def key(self) -> str:
        return self.name

    def __repr__(self) -> str:
        return f"<prompt {self.name}>"

    # -- what clients and the server are told ----------------------------

    def definition(self) -> dict[str, Any]:
        schema = self._schema()
        required = schema.get("required", ())
        choices = self.choices or {}
        arguments = [
            _argument(name, details, choices.get(name), is_required=name in required)
            for name, details in schema.get("properties", {}).items()
        ]
        fields = {
            "name": self.name,
            "title": self.title,
            "description": self.description or self._documentation()[0] or None,
            "arguments": arguments or None,
            "icons": self.icons,
            "_meta": self.meta,
        }
        return {key: value for key, value in fields.items() if value is not None}

    def extra(self) -> dict[str, Any]:
        from ..kit import choices

        schema = self._schema()
        facts: dict[str, Any] = {"arguments": schema}
        facts.update(choices.describe(self.choices or {}, schema.get("properties", {}), repr(self)))
        if self.timeout is not None:
            facts["timeout"] = self.timeout
        if self.tool:
            facts["tool"] = True
        return facts

    def _schema(self) -> dict[str, Any]:
        return self._analyse().schema

    def _documentation(self) -> tuple[str, dict[str, str]]:
        from ..kit.docstring import parse

        # A class without a docstring would inherit the one of Prompt.
        own, details = parse(type(self).__dict__.get("__doc__"))
        text, more = parse(self.fill.__doc__)
        return own or text, {**details, **more}

    def _analyse(self) -> Parameters:
        if self._analysis is None:
            from ..kit import hints

            self._analysis = hints.parameters(self.fill, self._documentation()[1])
        return self._analysis

    # -- running ---------------------------------------------------------

    def handle(self, params: dict[str, Any], context: Context) -> dict[str, Any]:
        """Call :meth:`fill` with checked arguments and convert what it returns.

        ``params`` are the ``arguments``, and in ``max_text`` how many characters
        the prompt should have at most.
        """
        parameters = self._analyse()
        try:
            arguments = parameters.convert(params["arguments"])
        except ValueError as exc:  # such as a 13th month
            raise ToolError(f"An argument cannot be used: {exc}") from exc
        if parameters.context is not None:
            arguments[parameters.context] = context
        return {"messages": to_messages(context._link.finish(self.fill(**arguments)))}

    def complete(self, params: dict[str, Any], context: Context) -> dict[str, Any]:
        from ..kit import choices

        function = (self.choices or {}).get(params["argument"])
        if not callable(function):
            return {"values": [], "ranked": True}
        return choices.ask(function, params, context)


def _argument(
    name: str, details: dict[str, Any], choices: Any, *, is_required: bool
) -> dict[str, Any]:
    """What people are told about an argument. There is no room for a schema."""
    text = details.get("description", "")
    allowed = [str(value) for value in details.get("enum", ()) if value is not None]
    notes = []
    if not allowed and isinstance(choices, (list, tuple)) and len(choices) <= _MAX_NAMED:
        allowed = [str(value) for value in choices]
        notes.append(f"such as {', '.join(allowed)}")
    elif allowed:
        notes.append(f"one of: {', '.join(allowed)}")
    if all(value in text for value in allowed):
        notes.clear()  # it says so itself
    default = details.get("default")
    if default not in (None, "", False) and "efault" not in text:
        notes.append(f"{default} if left out")
    if notes:
        note = "; ".join(notes)
        text = f"{text} ({note})" if text else note
    found: dict[str, Any] = {"name": name}
    if "title" in details:
        found["title"] = details["title"]
    if text:
        found["description"] = text
    found["required"] = is_required
    return found


class FunctionPrompt(Prompt):
    """A prompt made from a function. Usually created with :func:`prompt`."""

    abstract = True

    def __init__(self, function: Callable[..., Any], **options: Any) -> None:
        self.fill = function
        for name, value in options.items():
            if name.startswith("_") or name not in Prompt.__annotations__ or name == "fill":
                raise TypeError(f"prompt() has no option {name!r}")
            setattr(self, name, value)
        self.name = self.name or getattr(function, "__name__", "")
        super().__init__()

    def _documentation(self) -> tuple[str, dict[str, str]]:
        from ..kit.docstring import parse

        return parse(self.fill.__doc__)


class TextPrompt(Prompt):
    """A prompt that is a text with gaps::

        TextPrompt("explain", "Explain {{ topic }} to {{ audience|default('a child') }}.")

    The names in it are the arguments. ``arguments`` can say more about them: a
    description each, or a dict with ``description``, ``default``, ``choices``
    and ``required``. See :mod:`hallway.prompts.template` for what else the text
    may contain.
    """

    abstract = True

    def __init__(
        self,
        name: str,
        text: str,
        *,
        title: str | None = None,
        description: str | None = None,
        arguments: Mapping[str, str | Mapping[str, Any] | None] | None = None,
        tool: bool = False,
        max_text: int | None = None,
        timeout: float | None = None,
        icons: list[dict[str, Any]] | None = None,
        meta: dict[str, Any] | None = None,
        part: Part | None = None,
        file: str = "",
        line: int = 1,
    ) -> None:
        """``max_text`` is how many characters the prompt may have when it is filled in.

        ``part`` finds the texts for ``{% include %}``, while ``file`` and
        ``line`` say where the text comes from.
        """
        from .template import Template

        self.name = name
        self.title = title
        self.description = description
        self.tool = tool
        self.max_text = max_text
        self.timeout = timeout
        self.icons = icons
        self.meta = meta
        self.template: Template = Template(text, file or name, part=part, line=line)
        self._arguments = self._describe(arguments)
        self.choices = _choices(self._arguments, file or name)
        super().__init__()

    def fill(self, **values: Any) -> str:
        """The text, without a server. It then cannot use tools and resources."""
        return self.template.render(**self._completed(values))

    def _describe(
        self, given: Mapping[str, str | Mapping[str, Any] | None] | None
    ) -> dict[str, dict[str, Any]]:
        """All that is known about each argument, in the order of a form."""
        from .expressions import TemplateError
        from .filters import similar

        needs = self.template.needs()
        if given is None:
            return {name: {"required": is_needed} for name, is_needed in needs.items()}
        found: dict[str, dict[str, Any]] = {}
        for name, about in given.items():
            details = dict(about) if isinstance(about, dict) else {"description": about}
            for key in details:
                if key not in _DETAILS:
                    hint = similar(key, _DETAILS)
                    raise TemplateError(
                        f"{name} has the unknown detail {key!r}{hint}", 0, self.name
                    )
            details = {key: value for key, value in details.items() if value is not None}
            if "default" in details:
                details["required"] = False
            details.setdefault("required", needs.get(name, False))
            details["required"] = details["required"] not in (False, "false", "no")
            found[name] = details
        for use in self.template.uses:
            # What a part can do without is a matter of the part alone.
            if use.name not in found and not (use.is_included and use.is_guarded):
                raise TemplateError(
                    f"{use.name} is not among the arguments{similar(use.name, found)}",
                    use.line,
                    self.template.name,
                )
        return found

    def _schema(self) -> dict[str, Any]:
        properties = {
            name: {
                "type": "string",
                **{key: str(details[key]) for key in ("title", "description") if key in details},
                **({"default": str(details["default"])} if "default" in details else {}),
            }
            for name, details in self._arguments.items()
        }
        required = [name for name, details in self._arguments.items() if details["required"]]
        schema: dict[str, Any] = {"type": "object", "properties": properties}
        if required:
            schema["required"] = required
        schema["additionalProperties"] = False
        return schema

    def _documentation(self) -> tuple[str, dict[str, str]]:
        return "", {}

    def _completed(self, values: Mapping[str, Any]) -> dict[str, Any]:
        """All arguments. What is not given has its default or is None."""
        defaults = {name: details.get("default") for name, details in self._arguments.items()}
        return {**defaults, **values}

    def handle(self, params: dict[str, Any], context: Context) -> dict[str, Any]:
        limits = [limit for limit in (self.max_text, params.get("max_text")) if limit]
        messages = self.template.fill(
            self._completed(params["arguments"]), context, limit=min(limits, default=None)
        )
        if not messages:
            raise ToolError("The prompt is empty.")
        return {"messages": messages}

    def complete(self, params: dict[str, Any], context: Context) -> dict[str, Any]:
        """Work out the value of an expression in the header of a file."""
        from ..kit.choices import MAX_VALUES
        from . import filters
        from .template import Expression

        expression = (self.choices or {}).get(params["argument"])
        if not isinstance(expression, Expression):
            return super().complete(params, context)
        known = params["arguments"]
        if not expression.names <= known.keys():
            return {"values": [], "ranked": True}  # it depends on what is not chosen yet
        found = filters.items(expression(known, context))[:MAX_VALUES]
        return {"values": [filters.text(value) for value in found], "ranked": False}


def _choices(arguments: dict[str, dict[str, Any]], label: str) -> Choices:
    """What to suggest for the arguments: lists, functions, or ``{{ expressions }}``."""
    from .expressions import TemplateError
    from .template import Expression

    found: dict[str, Any] = {}
    for name, details in arguments.items():
        choices = details.get("choices")
        if isinstance(choices, str) and choices.startswith("{{"):
            try:
                choices = Expression(choices)
            except TemplateError as exc:
                raise TemplateError(f"the choices for {name}: {exc.message}", 0, label) from None
        elif isinstance(choices, str):
            raise TemplateError(f"the choices for {name} must be a list or {{{{ ... }}}}", 0, label)
        if choices is not None:
            found[name] = choices
    return found


if TYPE_CHECKING:

    @overload
    def prompt(function: Function, /) -> Function: ...
    @overload
    def prompt(
        *,
        name: str = "",
        title: str | None = None,
        description: str | None = None,
        choices: Choices | None = None,
        tool: bool = False,
        timeout: float | None = None,
        icons: list[dict[str, Any]] | None = None,
        meta: dict[str, Any] | None = None,
    ) -> Callable[[Function], Function]: ...
    def prompt(function: Any = None, /, **options: Any) -> Any: ...

else:

    def prompt(function=None, /, **options):
        """Make a function available as a prompt::

            @prompt(choices={"audience": ["a child", "an expert"]})
            def explain(topic: str, audience: str = "a child") -> str:
                \"\"\"Explains something in simple words.\"\"\"
                return f"Explain {topic} to {audience}."

        The options are the attributes of :class:`Prompt`. The function itself
        does not change and can still be called as before.
        """

        def decorate(function):
            mark(function, FunctionPrompt(function, **options))
            return function

        return decorate if function is None else decorate(function)
