"""From type hints to JSON Schema, and from JSON values to Python objects.

Both come from the same analysis: whatever the schema of a parameter accepts,
its converter can handle. ``inspect`` would help here, but it takes longer to
import than a typical tool takes to run.
"""

from __future__ import annotations

import keyword
import sys
import typing

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable
    from typing import Any

    #: Turns a value that matches the schema into what the function expects.
    Convert = Callable[[Any], Any]
    Shape = tuple[dict[str, Any], Convert | None]

_ALIASES = {
    "ge": "minimum",
    "gt": "exclusiveMinimum",
    "le": "maximum",
    "lt": "exclusiveMaximum",
}


class HintError(TypeError):
    """A type hint cannot be expressed in JSON Schema."""


class Field:
    """Describes a parameter more closely, inside ``Annotated``::

        limit: Annotated[int, Field("How many results", minimum=1, maximum=50)] = 10

    The names are those of JSON Schema. They may also be written the Python way
    (``max_length``), and ``ge``, ``gt``, ``le`` and ``lt`` work as well.
    """

    __slots__ = ("schema",)

    def __init__(self, description: str | None = None, **schema: Any) -> None:
        self.schema: dict[str, Any] = {}
        if description is not None:
            self.schema["description"] = description
        for name, value in schema.items():
            first, *others = name.strip("_").split("_")
            camel = first + "".join(word.capitalize() for word in others)
            self.schema[_ALIASES.get(name, camel)] = value

    def __repr__(self) -> str:
        return f"Field({self.schema})"


class Parameters:
    """What a function accepts."""

    __slots__ = ("_converters", "context", "event", "names", "schema")

    def __init__(
        self,
        schema: dict[str, Any],
        converters: dict[str, Convert],
        names: dict[str, str],
        context: str | None,
        event: str | None = None,
    ) -> None:
        self.schema = schema
        self._converters = converters
        #: From the name in JSON to the one in Python, where they differ.
        self.names = names
        #: The parameter that receives the :class:`~hallway.kit.context.Context`.
        self.context = context
        #: The one that receives the :class:`~hallway.events.event.Event`.
        self.event = event

    def convert(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """Prepare validated JSON arguments for the call."""
        converted = {}
        for name, value in arguments.items():
            convert = self._converters.get(name)
            converted[self.names.get(name, name)] = value if convert is None else convert(value)
        return converted


def parameters(
    function: Callable[..., Any], descriptions: dict[str, str], *, has_event: bool = False
) -> Parameters:
    """Analyse the signature of a function, method or callable object.

    ``has_event`` says that it is a handler, so that a parameter may be the event.
    """
    if not hasattr(function, "__code__") and not hasattr(function, "__func__"):
        function = getattr(function, "__call__", function)  # noqa: B004
    plain = _unwrap(function)
    code = getattr(plain, "__code__", None)
    if code is None:
        raise HintError(f"{function!r} is not written in Python; its parameters are unknown")
    if code.co_flags & 0x04:
        raise HintError(f"{plain.__name__}: *args has no equivalent in JSON")
    if code.co_posonlyargcount:
        raise HintError(f"{plain.__name__}: parameters before / cannot be passed by name")
    names = list(code.co_varnames[: code.co_argcount + code.co_kwonlyargcount])
    positional = names[: code.co_argcount]
    defaults = dict(
        zip(reversed(positional), reversed(plain.__defaults__ or ()), strict=False),
        **(plain.__kwdefaults__ or {}),
    )
    if getattr(function, "__self__", None) is not None:
        names.pop(0)
    hints = _hints_of(plain)
    wanted: dict[str, Any] = {}
    context = event = None
    for name in names:
        hint = hints.get(name, typing.Any)
        kind = getattr(hint, "__name__", "")
        if name == "ctx" or kind == "Context":
            context = name
            continue
        if has_event and (name == "event" or kind == "Event"):
            event = name
            continue
        wanted[name] = hint
    with_others = bool(code.co_flags & 0x08)  # has **kwargs
    found = fields(wanted, defaults, descriptions, with_others=with_others)
    found.context, found.event = context, event
    return found


def fields(
    hints: dict[str, Any],
    defaults: dict[str, Any],
    descriptions: dict[str, str],
    *,
    what: str = "parameter",
    with_others: bool = False,
) -> Parameters:
    """Analyse values that have names, by their type hints."""
    analysis = _Analysis()
    properties: dict[str, Any] = {}
    converters: dict[str, Convert] = {}
    renamed: dict[str, str] = {}
    required = []
    for name, hint in hints.items():
        # "from_" stands for "from", which Python does not allow as a name.
        public = name[:-1] if name.endswith("_") and keyword.iskeyword(name[:-1]) else name
        if public != name:
            renamed[public] = name
        try:
            schema, convert = analysis.shape(hint)
        except HintError as exc:
            raise HintError(f"{what} {name}: {exc}") from None
        default: Any = defaults.get(name)
        if hasattr(type(default), "__members__"):  # an Enum
            default = default.value
        if name not in defaults:
            required.append(public)
        elif default is None:
            schema = _without_null(schema)
        elif _is_json(default):
            schema["default"] = default
        if public in descriptions:
            schema.setdefault("description", descriptions[public])
        properties[public] = schema
        if convert is not None:
            converters[public] = convert
    result: dict[str, Any] = {"type": "object"}
    if properties:
        result["properties"] = properties
    if required:
        result["required"] = required
    if not with_others:
        result["additionalProperties"] = False
    if analysis.definitions:
        result["$defs"] = analysis.definitions
    return Parameters(result, converters, renamed, None)


def result_schema(function: Callable[..., Any]) -> dict[str, Any] | None:
    """The schema of what a function returns, if that is structured data."""
    from .reply import Reply

    try:
        hint = _hints_of(_unwrap(function)).get("return")
        # Plain text has no structure, and "Any" says nothing.
        if hint in (None, type(None), str, Reply, typing.Any, object):
            return None
        analysis = _Analysis(output=True)
        schema, _ = analysis.shape(hint)
    except TypeError:  # an image or another type that JSON does not know
        return None
    if not schema:
        return None
    if analysis.definitions:
        schema["$defs"] = analysis.definitions
    return schema


def media_type(function: Callable[..., Any]) -> str | None:
    """The MIME type of what a function returns, as far as its hint tells."""
    hint = _hints_of(_unwrap(function)).get("return")
    if type(hint).__name__ == "UnionType" or typing.get_origin(hint) is typing.Union:
        members = [member for member in typing.get_args(hint) if member is not type(None)]
        hint = members[0] if len(members) == 1 else None
    if hint is str:
        return "text/plain"
    if hint is bytes or result_schema(function) is None:
        return None
    return "application/json"


def names_of(function: Callable[..., Any]) -> tuple[list[str], set[str]]:
    """The names of a function's parameters, and those that need a value."""
    plain = _unwrap(function)
    code = getattr(plain, "__code__", None)
    if code is None:
        raise HintError(f"{function!r} is not written in Python; its parameters are unknown")
    positional = list(code.co_varnames[: code.co_argcount])
    others = list(code.co_varnames[code.co_argcount : code.co_argcount + code.co_kwonlyargcount])
    optional = {*positional[len(positional) - len(plain.__defaults__ or ()) :]}
    optional.update(plain.__kwdefaults__ or ())
    if getattr(function, "__self__", None) is not None:
        positional.pop(0)
    names = positional + others
    return names, {name for name in names if name not in optional}


def shape_of(hint: Any) -> Shape:
    """The schema for one hint, a :class:`Field` or a ready-made schema."""
    if isinstance(hint, Field):
        return dict(hint.schema), None
    if isinstance(hint, dict):
        return dict(hint), None
    return _Analysis().shape(hint)


def _unwrap(function: Any) -> Any:
    function = getattr(function, "__func__", function)
    while hasattr(function, "__wrapped__"):  # decorated with functools.wraps
        function = function.__wrapped__
    return function


def _hints_of(function: Any) -> dict[str, Any]:
    scope = getattr(function, "__globals__", {})
    known = {}
    if "Context" not in scope:
        # It is often imported for type checkers only.
        from .context import Context

        known["Context"] = Context
    try:
        return typing.get_type_hints(function, scope, known, include_extras=True)
    except NameError as exc:
        raise HintError(
            f"{function.__name__}: a type hint uses a name that is not defined ({exc}). "
            "If it is imported for type checkers only, import it normally."
        ) from None


class _Analysis:
    """Turns hints into schemas. Remembers classes that contain themselves."""

    def __init__(self, *, output: bool = False) -> None:
        #: Whether the schema describes a result rather than a parameter.
        self._output = output
        self.definitions: dict[str, Any] = {}
        self._open: list[type] = []
        self._recursive: set[type] = set()

    def shape(self, hint: Any) -> Shape:
        origin = typing.get_origin(hint)
        if origin is typing.Annotated:
            return self._annotated(hint)
        if origin is typing.Literal:
            return _enumeration(list(typing.get_args(hint))), None
        if origin is typing.Union or type(hint).__name__ == "UnionType":
            return self._union(typing.get_args(hint))
        if getattr(origin, "__name__", "") in ("Required", "NotRequired", "ReadOnly"):
            return self.shape(typing.get_args(hint)[0])
        if origin is not None:
            return self._generic(hint, origin, typing.get_args(hint))
        if hasattr(hint, "__supertype__"):  # NewType
            return self.shape(hint.__supertype__)
        if type(hint).__name__ == "TypeAliasType":  # type Name = ...
            return self.shape(hint.__value__)
        if isinstance(hint, typing.TypeVar):
            return self.shape(hint.__bound__ or typing.Any)
        if hint is typing.Any or hint is object:
            return {}, None
        if hint is None:
            hint = type(None)
        if not isinstance(hint, type):
            raise HintError(f"{hint!r} is not a type that JSON Schema can describe")
        return self._class(hint)

    def _class(self, cls: type) -> Shape:
        if typing.is_typeddict(cls) or hasattr(cls, "__dataclass_fields__"):
            return self._record(cls)
        enum = sys.modules.get("enum")
        if enum is not None and issubclass(cls, enum.Enum):
            return _enum(cls)
        for base in cls.__mro__:
            simple = _SIMPLE.get((base.__module__, base.__qualname__))
            if simple is not None:
                schema, convert = simple
                if self._output and "type" in schema:
                    schema = {"type": schema["type"]}
                return dict(schema), None if convert is None else convert(cls)
        if cls in _GENERIC:
            return self._generic(cls, cls, ())
        raise HintError(f"{cls.__qualname__} is not a type that JSON Schema can describe")

    def _annotated(self, hint: Any) -> Shape:
        schema, convert = self.shape(hint.__origin__)
        for extra in hint.__metadata__:
            if isinstance(extra, str):
                schema = {**schema, "description": extra}
            elif isinstance(extra, Field):
                schema = {**schema, **extra.schema}
            elif isinstance(extra, dict):
                schema = {**schema, **extra}
        return schema, convert

    def _union(self, members: tuple[Any, ...]) -> Shape:
        shapes = [self.shape(member) for member in members if member is not type(None)]
        optional = len(shapes) < len(members)
        if len(shapes) == 1:
            schema, convert = shapes[0]
            if optional:
                schema = _or_null(schema)
            if convert is None or not optional:
                return schema, convert
            only = convert
            return schema, lambda value: None if value is None else only(value)
        schemas = [schema for schema, _ in shapes]
        if optional:
            schemas.append({"type": "null"})
        if all(set(schema) == {"type"} for schema in schemas):
            combined: dict[str, Any] = {"type": _flatten([s["type"] for s in schemas])}
        else:
            combined = {"anyOf": schemas}
        if all(convert is None for _, convert in shapes):
            return combined, None
        return combined, lambda value: _convert_first(shapes, value)

    def _generic(self, hint: Any, origin: Any, arguments: tuple[Any, ...]) -> Shape:
        build = _GENERIC.get(origin)
        if build is tuple:
            return self._tuple(arguments)
        if build is dict:
            if arguments and arguments[0] not in (str, typing.Any):
                raise HintError(f"{hint}: the keys of a JSON object are always text")
            schema: dict[str, Any] = {"type": "object"}
            if len(arguments) < 2:
                return schema, None
            values, convert = self.shape(arguments[1])
            if values:
                schema["additionalProperties"] = values
            if convert is None:
                return schema, None
            each = convert
            return schema, lambda value: {key: each(item) for key, item in value.items()}
        if build is None:
            raise HintError(f"{hint} is not a type that JSON Schema can describe")
        schema = {"type": "array"}
        items, convert = self.shape(arguments[0]) if arguments else ({}, None)
        if items:
            schema["items"] = items
        if build is not list:
            schema["uniqueItems"] = True
        elif convert is None:
            return schema, None
        item = convert or _same
        return schema, lambda value: build(item(element) for element in value)

    def _tuple(self, arguments: tuple[Any, ...]) -> Shape:
        if not arguments:
            return {"type": "array"}, tuple
        if len(arguments) == 2 and arguments[1] is ...:
            items, convert = self.shape(arguments[0])
            item = convert or _same
            schema = {"type": "array", **({"items": items} if items else {})}
            return schema, lambda value: tuple(item(element) for element in value)
        shapes = [self.shape(argument) for argument in arguments]
        converters = [convert or _same for _, convert in shapes]
        fixed: dict[str, Any] = {
            "type": "array",
            "prefixItems": [schema for schema, _ in shapes],
            "items": False,
            "minItems": len(shapes),
        }
        return fixed, lambda value: tuple(
            convert(element) for convert, element in zip(converters, value, strict=False)
        )

    def _record(self, cls: Any) -> Shape:
        """A TypedDict or a dataclass."""
        name = cls.__name__
        if cls in self._open:
            self._recursive.add(cls)

            def convert_later(value: Any) -> Any:
                return _RECORDS[cls](value)  # set when this class is finished

            return {"$ref": f"#/$defs/{name}"}, convert_later
        self._open.append(cls)
        hints = typing.get_type_hints(cls, include_extras=True)
        defaults: dict[str, Any] = {}
        if typing.is_typeddict(cls):
            required = [key for key, hint in hints.items() if _is_required(cls, key, hint)]
            build: Any = dict
        else:
            import dataclasses

            fields = [field for field in dataclasses.fields(cls) if field.init]
            hints = {field.name: hints[field.name] for field in fields}
            missing = dataclasses.MISSING
            defaults = {f.name: f.default for f in fields if f.default is not missing}
            required = [
                field.name
                for field in fields
                if self._output or (field.default is missing and field.default_factory is missing)
            ]
            build = cls
        properties = {}
        converters = {}
        for key, hint in hints.items():
            schema, convert = self.shape(hint)
            if not self._output and defaults.get(key) is not None and _is_json(defaults[key]):
                schema["default"] = defaults[key]
            properties[key] = schema
            if convert is not None:
                converters[key] = convert
        self._open.pop()
        result: dict[str, Any] = {"type": "object", "properties": properties}
        if required:
            result["required"] = required
        if not self._output:
            result["additionalProperties"] = False

        def convert_record(value: dict[str, Any]) -> Any:
            return build(**{key: converters.get(key, _same)(item) for key, item in value.items()})

        _RECORDS[cls] = convert_record
        if cls in self._recursive:
            self.definitions[name] = result
            result = {"$ref": f"#/$defs/{name}"}
        needed = build is not dict or converters
        return result, convert_record if needed else None


#: Converters of classes that contain themselves.
_RECORDS: dict[type, Convert] = {}


# -- simple types --------------------------------------------------------


def _same(value: Any) -> Any:
    return value


def _to_time(cls: Any) -> Convert:
    def convert(value: str) -> Any:
        # Python understands "Z" since 3.11 only.
        return cls.fromisoformat(value[:-1] + "+00:00" if value[-1:] in ("Z", "z") else value)

    return convert


def _to_path(cls: Any) -> Convert:
    def convert(value: str) -> Any:
        from ..device.paths import expand_path

        return cls(expand_path(value))

    return convert


def _to_bytes(cls: Any) -> Convert:
    def convert(value: str) -> Any:
        from binascii import a2b_base64

        return cls(a2b_base64(value))

    return convert


# The standard formats demand a time zone. Models rarely know it, and invent one
# if they are told that it is missing. Local time is what people mean anyway.
_CLOCK = r"^\d\d:\d\d(:\d\d)?$"
_MOMENT = r"^\d{4}-\d\d-\d\d[T ]\d\d:\d\d(:\d\d(\.\d+)?)?([Zz]|[+-]\d\d:\d\d)?$"

#: The JSON Schema for a class and what creates its converter. A subclass is
#: looked up by its first base class in this table.
_SIMPLE: dict[tuple[str, str], tuple[dict[str, Any], Callable[[Any], Convert | None] | None]] = {
    ("builtins", "bool"): ({"type": "boolean"}, None),
    # JSON does not tell 5 from 5.0, but range() does.
    ("builtins", "int"): ({"type": "integer"}, lambda cls: cls),
    ("builtins", "float"): ({"type": "number"}, lambda cls: cls),
    ("builtins", "str"): ({"type": "string"}, lambda cls: None if cls is str else cls),
    ("builtins", "NoneType"): ({"type": "null"}, None),
    ("builtins", "bytes"): ({"type": "string", "contentEncoding": "base64"}, _to_bytes),
    ("datetime", "datetime"): ({"type": "string", "pattern": _MOMENT}, _to_time),
    ("datetime", "date"): ({"type": "string", "format": "date"}, _to_time),
    ("datetime", "time"): ({"type": "string", "pattern": _CLOCK}, _to_time),
    ("uuid", "UUID"): ({"type": "string", "format": "uuid"}, lambda cls: cls),
    ("pathlib", "PurePath"): ({"type": "string"}, _to_path),
    ("pathlib._local", "PurePath"): ({"type": "string"}, _to_path),
}


def _is_required(cls: Any, key: str, hint: Any) -> bool:
    """Whether a key of a TypedDict must be present."""
    # The class itself gets this wrong if its annotations are strings.
    mark = getattr(typing.get_origin(hint), "__name__", "")
    if mark in ("Required", "NotRequired"):
        return bool(mark == "Required")
    return key in cls.__required_keys__


def _generic_types() -> dict[Any, Any]:
    from collections import abc

    return {
        **dict.fromkeys((list, abc.Sequence, abc.MutableSequence, abc.Iterable), list),
        **dict.fromkeys((abc.Collection,), list),
        **dict.fromkeys((set, abc.Set, abc.MutableSet), set),
        frozenset: frozenset,
        tuple: tuple,
        **dict.fromkeys((dict, abc.Mapping, abc.MutableMapping), dict),
    }


#: From the type in a hint to the one that the function receives.
_GENERIC = _generic_types()


def _enumeration(values: list[Any]) -> dict[str, Any]:
    if all(isinstance(value, str) for value in values):
        return {"type": "string", "enum": values}
    return {"enum": values}


def _enum(cls: Any) -> Shape:
    members = list(cls)
    if all(isinstance(member.value, (str, int, float)) for member in members):
        return _enumeration([member.value for member in members]), cls
    return _enumeration([member.name for member in members]), lambda name: cls[name]


def _flatten(types: list[Any]) -> list[str]:
    flat: list[str] = []
    for entry in types:
        flat += [t for t in ([entry] if isinstance(entry, str) else entry) if t not in flat]
    return flat


def _or_null(schema: dict[str, Any]) -> dict[str, Any]:
    if "enum" in schema:
        rest = {key: value for key, value in schema.items() if key != "type"}
        return {**rest, "enum": [*schema["enum"], None]}
    if "type" in schema:
        # Other keywords, such as "minimum", say nothing about null.
        return {**schema, "type": _flatten([schema["type"], "null"])}
    if "anyOf" in schema:
        return {**schema, "anyOf": [*schema["anyOf"], {"type": "null"}]}
    return {"anyOf": [schema, {"type": "null"}]} if schema else {}


def _without_null(schema: dict[str, Any]) -> dict[str, Any]:
    """For a parameter whose default is None: leaving it out says the same."""
    schema = dict(schema)
    if isinstance(schema.get("type"), list):
        rest = [t for t in schema["type"] if t != "null"]
        schema["type"] = rest[0] if len(rest) == 1 else rest
    if "enum" in schema:
        values = [value for value in schema["enum"] if value is not None]
        schema.update(_enumeration(values))
    if "anyOf" in schema:
        choices = [choice for choice in schema["anyOf"] if choice != {"type": "null"}]
        if len(choices) == 1:
            schema = {**choices[0], **{k: v for k, v in schema.items() if k != "anyOf"}}
        else:
            schema["anyOf"] = choices
    return schema


def _is_json(value: Any) -> bool:
    if isinstance(value, (list, tuple)):
        return all(_is_json(item) for item in value)
    if isinstance(value, dict):
        return all(isinstance(key, str) and _is_json(item) for key, item in value.items())
    return value is None or type(value) in (str, int, float, bool)


_JSON_TYPES: dict[str, type | tuple[type, ...]] = {
    "string": str,
    "integer": (int, float),
    "number": (int, float),
    "boolean": bool,
    "array": list,
    "object": dict,
    "null": type(None),
}


def _convert_first(shapes: list[Shape], value: Any) -> Any:
    """Convert to the first member of a union that the value fits."""
    if value is None:
        return None
    for schema, convert in shapes:
        if _fits(schema, value):
            return value if convert is None else convert(value)
    return value


def _fits(schema: dict[str, Any], value: Any) -> bool:
    if "enum" in schema:
        return value in schema["enum"]
    kinds = schema.get("type")
    if kinds is None:
        return True
    names = [kinds] if isinstance(kinds, str) else kinds
    if isinstance(value, bool):
        return "boolean" in names
    if not any(isinstance(value, _JSON_TYPES[name]) for name in names):
        return False
    if "format" in schema:
        from ..registry.formats import FORMATS

        checker = FORMATS.get(schema["format"])
        return checker is None or bool(checker[0](value))
    if isinstance(value, dict):
        known = schema.get("properties", {})
        extra = schema.get("additionalProperties") is not False
        return all(key in value for key in schema.get("required", ())) and (
            extra or all(key in known for key in value)
        )
    return True
