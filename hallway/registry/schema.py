"""JSON Schema validation, made for checking the arguments of tools.

Supports the dialects 2020-12, which MCP uses, and draft-07, which many
existing schemas declare. A schema is compiled once into nested functions and
can then be applied often. References to other documents are never fetched:
they resolve within the schema or to documents passed in, or are an error.

Messages are written for language models, which read them and try again: they
say what was expected, what was found, and suggest similar names.
"""

from __future__ import annotations

import json
import math

from .formats import FORMATS
from .regex import PatternError, TooComplex, compile_pattern

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping
    from typing import Any

    Path = tuple[str | int, ...]
    #: ``check(run, value, path, scope, report, marks) -> valid``
    Check = Callable[["_Run", Any, Path, tuple["_Resource", ...], "_Report | None", Any], bool]

DIALECT_2020 = "https://json-schema.org/draft/2020-12/schema"
DIALECT_07 = "http://json-schema.org/draft-07/schema"

#: Bounds for schemas, which may come from other programs.
MAX_DEPTH = 60
MAX_SUBSCHEMAS = 5000
#: Bound for one validation. Only pathological schemas come near it.
MAX_STEPS = 500_000

_TYPES = ("null", "boolean", "object", "array", "number", "string", "integer")

# Where subschemas are, per dialect: directly, in a list, or in a map.
_ONE = {
    DIALECT_2020: (
        *("items", "contains", "additionalProperties", "propertyNames", "if", "then", "else"),
        *("not", "unevaluatedItems", "unevaluatedProperties", "contentSchema"),
    ),
    DIALECT_07: (
        *("items", "additionalItems", "contains", "additionalProperties", "propertyNames"),
        *("if", "then", "else", "not"),
    ),
}
_MANY = {
    DIALECT_2020: ("allOf", "anyOf", "oneOf", "prefixItems"),
    DIALECT_07: ("allOf", "anyOf", "oneOf", "items"),
}
_NAMED = {
    DIALECT_2020: (
        *("$defs", "definitions", "properties", "patternProperties", "dependentSchemas"),
        "dependencies",  # replaced since, but still common
    ),
    DIALECT_07: ("definitions", "$defs", "properties", "patternProperties", "dependencies"),
}


class SchemaError(ValueError):
    """The schema itself is wrong, or uses something unsupported."""

    def __init__(self, message: str, pointer: str = "") -> None:
        super().__init__(f"{message} (at #{pointer})" if pointer else message)
        self.pointer = pointer


class Problem:
    """One reason why a value does not match a schema."""

    __slots__ = ("keyword", "message", "path")

    def __init__(self, path: Path, keyword: str, message: str) -> None:
        self.path = path
        self.keyword = keyword
        self.message = message

    @property
    def location(self) -> str:
        """The path in a readable form, e.g. ``items[0].name``."""
        text = ""
        for step in self.path:
            text += f"[{step}]" if isinstance(step, int) else f".{step}" if text else step
        return text

    def __str__(self) -> str:
        return f"{self.location}: {self.message}" if self.path else self.message

    def __repr__(self) -> str:
        return f"<Problem {self}>"


class Schema:
    """A compiled schema."""

    def __init__(
        self,
        document: Any,
        *,
        formats: bool = True,
        documents: Mapping[str, Any] | None = None,
    ) -> None:
        """
        ``formats=False`` turns the ``format`` keyword into a mere annotation.
        ``documents`` maps absolute URIs to schemas that ``$ref`` may refer to.
        """
        self.document = document
        self._root = _Compiler(document, formats, documents or {}).compile()

    def problems(self, value: Any, limit: int = 8) -> list[Problem]:
        """What is wrong with ``value``. An empty list means it is valid."""
        report = _Report(limit)
        try:
            self._root.evaluate(_Run(), value, (), (self._root.resource,), report, None)
        except _Enough:
            pass
        except (RecursionError, TooComplex):
            report.found.append(Problem((), "", "is too large or nested too deeply to be checked"))
        return report.found

    def is_valid(self, value: Any) -> bool:
        try:
            return self._root.evaluate(_Run(), value, (), (self._root.resource,), None, None)
        except (RecursionError, TooComplex):
            return False


class _Enough(Exception):
    """Enough problems have been found."""


class _Report:
    __slots__ = ("found", "limit")

    def __init__(self, limit: int) -> None:
        self.found: list[Problem] = []
        self.limit = limit

    def add(self, path: Path, keyword: str, message: str) -> None:
        self.found.append(Problem(path, keyword, message))
        if len(self.found) >= self.limit:
            raise _Enough


class _Run:
    __slots__ = ("steps",)

    def __init__(self) -> None:
        self.steps = 0


class _Marks:
    """Which parts of a value have been looked at, for ``unevaluated...``."""

    __slots__ = ("items", "names")

    def __init__(self) -> None:
        self.items: set[int] = set()
        self.names: set[str] = set()

    def merge(self, other: _Marks) -> None:
        self.items |= other.items
        self.names |= other.names


class _Resource:
    """A schema document, or a part of one that has its own ``$id``."""

    __slots__ = ("anchors", "dialect", "dynamic", "root", "uri")

    def __init__(self, uri: str, root: Any, dialect: str) -> None:
        self.uri = uri
        self.root = root
        self.dialect = dialect
        self.anchors: dict[str, Any] = {}
        self.dynamic: dict[str, Any] = {}


class _Node:
    """A compiled subschema."""

    __slots__ = ("checks", "resource", "tracks")

    def __init__(self, resource: _Resource, tracks: bool) -> None:
        self.resource = resource
        self.checks: list[Check] = []
        #: Whether anything in the document needs marks.
        self.tracks = tracks

    def evaluate(
        self,
        run: _Run,
        value: Any,
        path: Path,
        scope: tuple[_Resource, ...],
        report: _Report | None,
        marks: _Marks | None,
    ) -> bool:
        """Check a value. Without a report, stop at the first problem."""
        run.steps += 1
        if run.steps > MAX_STEPS:
            raise TooComplex
        if marks is None and self.tracks:
            marks = _Marks()
        if self.resource is not scope[-1]:
            scope = (*scope, self.resource)
        valid = True
        for check in self.checks:
            if not check(run, value, path, scope, report, marks):
                valid = False
                if report is None:
                    break
        return valid


class _Compiler:
    def __init__(self, document: Any, formats: bool, documents: Mapping[str, Any]) -> None:
        self.formats = formats
        self.documents = {uri.rstrip("#"): schema for uri, schema in documents.items()}
        self.resources: dict[str, _Resource] = {}
        #: The resource that each indexed subschema belongs to.
        self.owners: dict[int, _Resource] = {}
        self.nodes: dict[int, _Node] = {}
        self.pending: list[tuple[_Node, Any, str]] = []
        self.dynamic_names: set[str] = set()
        self.tracks = False
        self.count = 0
        self.root = self.index_document(document, "", DIALECT_2020)

    def compile(self) -> _Node:
        node = self.node(self.root.root, self.root, "")
        while self.pending:
            following, schema, pointer = self.pending.pop()
            self.fill(following, schema, pointer)
            if not self.pending:
                # Any schema with a matching anchor may be the target of a
                # $dynamicRef, so those must be compiled as well.
                for resource in list(self.resources.values()):
                    for name, target in resource.dynamic.items():
                        if name in self.dynamic_names:
                            self.node(target, resource, f"#{name}")
        return node

    # -- finding the way around in documents -----------------------------

    def index_document(self, document: Any, uri: str, dialect: str) -> _Resource:
        if isinstance(document, dict) and "$schema" in document:
            dialect = self.dialect(document["$schema"], "")
        resource = _Resource(uri, document, dialect)
        self.resources[uri] = resource
        self.index(document, resource, "", 0)
        return resource

    @staticmethod
    def dialect(declared: Any, pointer: str) -> str:
        name = declared.rstrip("#") if isinstance(declared, str) else declared
        if name in (DIALECT_2020, DIALECT_07):
            return str(name)
        raise SchemaError(
            f"unsupported schema dialect {declared!r}; use {DIALECT_2020}, or leave $schema out",
            pointer,
        )

    def index(self, schema: Any, resource: _Resource, pointer: str, depth: int) -> None:
        """Find all subschemas, their base URIs and anchors."""
        if not isinstance(schema, dict) or id(schema) in self.owners:
            return
        self.count += 1
        if depth > MAX_DEPTH or self.count > MAX_SUBSCHEMAS:
            raise SchemaError("the schema is too large or nested too deeply", pointer)
        dialect = resource.dialect
        identifier = schema.get("$id")
        if identifier is not None and not (dialect == DIALECT_07 and "$ref" in schema):
            if not isinstance(identifier, str):
                raise SchemaError("$id must be a string", pointer)
            if dialect == DIALECT_07 and identifier.startswith("#"):
                resource.anchors[identifier[1:]] = schema
            else:
                uri = _join(resource.uri, identifier).rstrip("#")
                if schema is resource.root:
                    resource.uri = uri
                else:
                    if "$schema" in schema:
                        dialect = self.dialect(schema["$schema"], pointer)
                    resource = _Resource(uri, schema, dialect)
                self.resources[uri] = resource
        self.owners[id(schema)] = resource
        if dialect == DIALECT_2020:
            for keyword in ("$anchor", "$dynamicAnchor"):
                name = schema.get(keyword)
                if name is not None:
                    if not isinstance(name, str):
                        raise SchemaError(f"{keyword} must be a string", pointer)
                    resource.anchors[name] = schema
                    if keyword == "$dynamicAnchor":
                        resource.dynamic[name] = schema
            if "unevaluatedItems" in schema or "unevaluatedProperties" in schema:
                self.tracks = True
        for keyword in _ONE[dialect]:
            self.index(schema.get(keyword), resource, f"{pointer}/{keyword}", depth + 1)
        for keyword in _MANY[dialect]:
            children = schema.get(keyword)
            if isinstance(children, list):
                for number, child in enumerate(children):
                    self.index(child, resource, f"{pointer}/{keyword}/{number}", depth + 1)
        for keyword in _NAMED[dialect]:
            children = schema.get(keyword)
            if isinstance(children, dict):
                for name, child in children.items():
                    self.index(child, resource, f"{pointer}/{keyword}/{name}", depth + 1)

    def find(self, reference: Any, base: _Resource, pointer: str) -> tuple[Any, _Resource, str]:
        """Resolve a reference: the schema, its resource, and the fragment."""
        if not isinstance(reference, str):
            raise SchemaError("a reference must be a string", pointer)
        uri, _, fragment = _join(base.uri, reference).partition("#")
        resource = self.resources.get(uri)
        if resource is None:
            if uri not in self.documents:
                raise SchemaError(
                    f"cannot resolve the reference {reference!r}; "
                    "other documents are never downloaded",
                    pointer,
                )
            resource = self.index_document(self.documents[uri], uri, base.dialect)
        if "%" in fragment:
            from urllib.parse import unquote

            fragment = unquote(fragment)
        if not fragment:
            return resource.root, resource, ""
        if not fragment.startswith("/"):
            if fragment not in resource.anchors:
                raise SchemaError(f"there is no anchor {fragment!r} in {uri or 'the schema'}")
            return resource.anchors[fragment], resource, fragment
        target = resource.root
        for step in fragment[1:].split("/"):
            key = step.replace("~1", "/").replace("~0", "~")
            if isinstance(target, dict) and key in target:
                target = target[key]
            elif isinstance(target, list) and key.isdigit() and int(key) < len(target):
                target = target[int(key)]
            else:
                raise SchemaError(f"the reference {reference!r} leads nowhere", pointer)
            resource = self.owners.get(id(target), resource)
        # The target may be in a place where no schema is expected.
        self.index(target, resource, fragment, 0)
        return target, self.owners.get(id(target), resource), ""

    # -- compiling -------------------------------------------------------

    def node(self, schema: Any, resource: _Resource, pointer: str) -> _Node:
        """The node for a subschema. It is filled later, so cycles are fine."""
        key = id(schema)
        if isinstance(schema, bool):
            node = _Node(resource, False)
            if not schema:
                node.checks.append(_never)
            return node
        if not isinstance(schema, dict):
            hint = ""
            if isinstance(schema, list) and pointer.endswith("/items"):
                hint = "; a list of schemas for single items is called prefixItems"
            raise SchemaError(
                f"a schema must be an object or a boolean, not {describe(schema)}{hint}", pointer
            )
        if key not in self.nodes:
            self.nodes[key] = _Node(self.owners.get(key, resource), self.tracks)
            self.pending.append((self.nodes[key], schema, pointer))
        return self.nodes[key]

    def fill(self, node: _Node, schema: dict[str, Any], pointer: str) -> None:
        dialect = node.resource.dialect
        if dialect == DIALECT_07 and "$ref" in schema:
            schema = {"$ref": schema["$ref"]}  # everything beside it is ignored
        keywords = _KEYWORDS_07 if dialect == DIALECT_07 else _KEYWORDS_2020
        context = _Context(self, node, schema, pointer)
        for keyword, build in keywords.items():
            if keyword in schema:
                check = build(context, schema[keyword], keyword)
                if check is not None:
                    node.checks.append(check)


class _Context:
    """What a keyword needs to know when it is compiled."""

    __slots__ = ("compiler", "node", "pointer", "schema")

    def __init__(
        self, compiler: _Compiler, node: _Node, schema: dict[str, Any], pointer: str
    ) -> None:
        self.compiler = compiler
        self.node = node
        self.schema = schema
        self.pointer = pointer

    def fail(self, keyword: str, expected: str) -> SchemaError:
        return SchemaError(f"{keyword} must be {expected}", self.pointer)

    def sub(self, schema: Any, *steps: str | int) -> _Node:
        pointer = self.pointer + "".join(f"/{step}" for step in steps)
        return self.compiler.node(schema, self.node.resource, pointer)

    def nodes(self, value: Any, keyword: str) -> list[_Node]:
        if not isinstance(value, list) or not value:
            raise self.fail(keyword, "a list of schemas that is not empty")
        return [self.sub(child, keyword, number) for number, child in enumerate(value)]

    def named_nodes(self, value: Any, keyword: str) -> dict[str, _Node]:
        if not isinstance(value, dict):
            raise self.fail(keyword, "an object")
        return {name: self.sub(child, keyword, name) for name, child in value.items()}

    def number(self, value: Any, keyword: str) -> int | float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise self.fail(keyword, "a number")
        return value

    def count(self, value: Any, keyword: str) -> int:
        number = self.number(value, keyword)
        if number < 0 or number != int(number):
            raise self.fail(keyword, "a non-negative integer")
        return int(number)

    def names(self, value: Any, keyword: str) -> list[str]:
        if not isinstance(value, list) or not all(isinstance(name, str) for name in value):
            raise self.fail(keyword, "a list of strings")
        return value

    def pattern(self, value: Any, keyword: str) -> Any:
        if not isinstance(value, str):
            raise self.fail(keyword, "a string")
        try:
            return compile_pattern(value)
        except PatternError as exc:
            raise SchemaError(str(exc), self.pointer) from None


# -- keywords for any type -----------------------------------------------


def _never(run: Any, value: Any, path: Any, scope: Any, report: Any, marks: Any) -> bool:
    if report is not None:
        report.add(path, "", "is not allowed")
    return False


def _reference(context: _Context, value: Any, keyword: str) -> Check:
    compiler = context.compiler
    schema, resource, anchor = compiler.find(value, context.node.resource, context.pointer)
    target = compiler.node(schema, resource, str(value))
    if keyword == "$dynamicRef" and anchor in resource.dynamic:
        compiler.dynamic_names.add(anchor)

        def dynamic(run: Any, value: Any, path: Any, scope: Any, report: Any, marks: Any) -> bool:
            for outer in scope:
                if anchor in outer.dynamic:
                    chosen = compiler.nodes[id(outer.dynamic[anchor])]
                    break
            else:
                chosen = target
            return _in_place(chosen, run, value, path, scope, report, marks)

        return dynamic

    def check(run: Any, value: Any, path: Any, scope: Any, report: Any, marks: Any) -> bool:
        return _in_place(target, run, value, path, scope, report, marks)

    return check


def _in_place(
    node: _Node, run: Any, value: Any, path: Any, scope: Any, report: Any, marks: Any
) -> bool:
    """Apply a subschema to the same value and keep its marks if it matches."""
    own = _Marks() if marks is not None else None
    valid = node.evaluate(run, value, path, scope, report, own)
    if valid and own is not None:
        marks.merge(own)
    return valid


def _type(context: _Context, value: Any, keyword: str) -> Check:
    names = (value,) if isinstance(value, str) else value
    if (
        not isinstance(names, (list, tuple))
        or not names
        or not all(isinstance(name, str) and name in _TYPES for name in names)
    ):
        raise context.fail("type", f"one of {', '.join(_TYPES)}, or a list of them")
    wanted = frozenset(names)
    expected = " or ".join(names)

    def check(run: Any, value: Any, path: Any, scope: Any, report: Any, marks: Any) -> bool:
        actual = type_name(value)
        if (
            actual in wanted
            or (actual == "integer" and "number" in wanted)
            or (actual == "number" and "integer" in wanted and value.is_integer())
        ):
            return True
        if report is not None:
            report.add(path, "type", f"expected {expected}, got {describe(value)}")
        return False

    return check


def _enum(context: _Context, value: Any, keyword: str) -> Check:
    if not isinstance(value, list):
        raise context.fail("enum", "a list")
    allowed = frozenset(identity(item) for item in value)
    shown = ", ".join(short(item) for item in value[:20]) + (", ..." if len(value) > 20 else "")

    def check(run: Any, value: Any, path: Any, scope: Any, report: Any, marks: Any) -> bool:
        if identity(value) in allowed:
            return True
        if report is not None:
            report.add(path, "enum", f"must be one of {shown}; got {short(value)}")
        return False

    return check


def _const(context: _Context, value: Any, keyword: str) -> Check:
    wanted, shown = identity(value), short(value)

    def check(run: Any, value: Any, path: Any, scope: Any, report: Any, marks: Any) -> bool:
        if identity(value) == wanted:
            return True
        if report is not None:
            report.add(path, "const", f"must be {shown}; got {short(value)}")
        return False

    return check


# -- combinations --------------------------------------------------------


def _all_of(context: _Context, value: Any, keyword: str) -> Check:
    nodes = context.nodes(value, keyword)

    def check(run: Any, value: Any, path: Any, scope: Any, report: Any, marks: Any) -> bool:
        valid = True
        for node in nodes:
            if not _in_place(node, run, value, path, scope, report, marks):
                valid = False
                if report is None:
                    break
        return valid

    return check


def _any_of(context: _Context, value: Any, keyword: str) -> Check:
    nodes = context.nodes(value, keyword)

    def check(run: Any, value: Any, path: Any, scope: Any, report: Any, marks: Any) -> bool:
        valid = False
        for node in nodes:
            if _in_place(node, run, value, path, scope, None, marks):
                valid = True
                if marks is None:
                    break
        if not valid and report is not None:
            _explain(nodes, run, value, path, scope, report, keyword)
        return valid

    return check


def _one_of(context: _Context, value: Any, keyword: str) -> Check:
    nodes = context.nodes(value, keyword)

    def check(run: Any, value: Any, path: Any, scope: Any, report: Any, marks: Any) -> bool:
        matching = [
            number
            for number, node in enumerate(nodes, 1)
            if node.evaluate(run, value, path, scope, None, None)
        ]
        if len(matching) == 1:
            if marks is not None:
                _in_place(nodes[matching[0] - 1], run, value, path, scope, None, marks)
            return True
        if report is not None:
            if matching:
                which = " and ".join(str(number) for number in matching)
                report.add(path, keyword, f"must match only one form, but matches forms {which}")
            else:
                _explain(nodes, run, value, path, scope, report, keyword)
        return False

    return check


def _explain(
    nodes: list[_Node],
    run: _Run,
    value: Any,
    path: Path,
    scope: tuple[_Resource, ...],
    report: _Report,
    keyword: str,
) -> None:
    """Say why none of several alternatives matches."""
    attempts: list[list[Problem]] = []
    for node in nodes:
        attempt = _Report(3)
        try:
            node.evaluate(run, value, path, scope, attempt, None)
        except _Enough:
            pass
        attempts.append(attempt.found)

    def is_type_error(found: list[Problem]) -> bool:
        return any(problem.keyword == "type" and problem.path == path for problem in found)

    # Alternatives of the right type are what the caller most likely meant.
    close = [found for found in attempts if found and not is_type_error(found)]
    if len(close) == 1:
        for problem in close[0]:
            report.add(problem.path, problem.keyword, problem.message)
        return
    if not close:
        expected = []
        for found in attempts:
            for problem in found:
                if problem.keyword == "type" and problem.path == path:
                    expected.append(problem.message[9:].rsplit(", got ", 1)[0])
        if expected:
            wanted = " or ".join(dict.fromkeys(expected))
            report.add(path, keyword, f"expected {wanted}, got {describe(value)}")
            return
    reasons = []
    for number, found in enumerate(attempts, 1):
        inner = [Problem(problem.path[len(path) :], "", problem.message) for problem in found]
        reasons.append(f"({number}) " + ", ".join(str(problem) for problem in inner))
    shown = "; ".join(reasons[:6]) + ("; ..." if len(reasons) > 6 else "")
    report.add(path, keyword, f"matches none of the allowed forms: {shown}")


def _not(context: _Context, value: Any, keyword: str) -> Check:
    node = context.sub(value, "not")

    def check(run: Any, value: Any, path: Any, scope: Any, report: Any, marks: Any) -> bool:
        if not node.evaluate(run, value, path, scope, None, None):
            return True
        if report is not None:
            report.add(path, "not", f"must not be {short(value)}")
        return False

    return check


def _if(context: _Context, value: Any, keyword: str) -> Check:
    condition = context.sub(value, "if")
    schema = context.schema
    then = context.sub(schema["then"], "then") if "then" in schema else None
    otherwise = context.sub(schema["else"], "else") if "else" in schema else None

    def check(run: Any, value: Any, path: Any, scope: Any, report: Any, marks: Any) -> bool:
        matches = _in_place(condition, run, value, path, scope, None, marks)
        branch = then if matches else otherwise
        return branch is None or _in_place(branch, run, value, path, scope, report, marks)

    return check


# -- strings and numbers -------------------------------------------------


def _length(context: _Context, value: Any, keyword: str) -> Check:
    limit = context.count(value, keyword)
    is_minimum = keyword == "minLength"

    def check(run: Any, value: Any, path: Any, scope: Any, report: Any, marks: Any) -> bool:
        if not isinstance(value, str):
            return True
        if len(value) >= limit if is_minimum else len(value) <= limit:
            return True
        if report is not None:
            bound = "at least" if is_minimum else "at most"
            report.add(path, keyword, f"must have {bound} {limit} characters, has {len(value)}")
        return False

    return check


def _pattern(context: _Context, value: Any, keyword: str) -> Check:
    pattern, source = context.pattern(value, keyword), value

    def check(run: Any, value: Any, path: Any, scope: Any, report: Any, marks: Any) -> bool:
        if not isinstance(value, str) or pattern.search(value):
            return True
        if report is not None:
            report.add(path, "pattern", f"{short(value)} does not match the pattern {source}")
        return False

    return check


def _format(context: _Context, value: Any, keyword: str) -> Check | None:
    if not isinstance(value, str):
        raise context.fail("format", "a string")
    if not context.compiler.formats or value not in FORMATS:
        return None
    name = value
    is_valid, example = FORMATS[name]

    def check(run: Any, value: Any, path: Any, scope: Any, report: Any, marks: Any) -> bool:
        if not isinstance(value, str) or is_valid(value):
            return True
        if report is not None:
            message = f"{short(value)} is not a valid {name}, such as {example}"
            report.add(path, "format", message)
        return False

    return check


def _bound(context: _Context, value: Any, keyword: str) -> Check:
    limit = context.number(value, keyword)

    def check(run: Any, value: Any, path: Any, scope: Any, report: Any, marks: Any) -> bool:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return True
        if keyword == "minimum":
            valid, bound = value >= limit, "at least"
        elif keyword == "maximum":
            valid, bound = value <= limit, "at most"
        elif keyword == "exclusiveMinimum":
            valid, bound = value > limit, "greater than"
        else:
            valid, bound = value < limit, "less than"
        if not valid and report is not None:
            report.add(path, keyword, f"must be {bound} {limit}; got {short(value)}")
        return valid

    return check


def _multiple_of(context: _Context, value: Any, keyword: str) -> Check:
    factor = context.number(value, keyword)
    if factor <= 0:
        raise context.fail("multipleOf", "greater than 0")

    def check(run: Any, value: Any, path: Any, scope: Any, report: Any, marks: Any) -> bool:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return True
        if is_multiple(value, factor):
            return True
        if report is not None:
            report.add(path, keyword, f"must be a multiple of {factor}; got {short(value)}")
        return False

    return check


def is_multiple(value: int | float, factor: int | float) -> bool:
    """Exact for decimal fractions: 0.0075 is a multiple of 0.0001."""
    if isinstance(value, int) and isinstance(factor, int):
        return value % factor == 0
    if not math.isfinite(value):  # JSON such as 1e999 becomes "infinity"
        return False
    digits, exponent = _decimal(value)
    factor_digits, factor_exponent = _decimal(factor)
    shift = exponent - factor_exponent
    if shift >= 0:
        # pow() keeps the numbers small even for something like 1e308.
        rest = digits * pow(10, shift, factor_digits) % factor_digits
    else:
        rest = digits % (factor_digits * 10 ** abs(shift))
    return rest == 0


def _decimal(value: int | float) -> tuple[int, int]:
    """A number as ``digits * 10**exponent``, as it would be written down."""
    mantissa, _, exponent = repr(value).partition("e")
    whole, _, fraction = mantissa.partition(".")
    return int(whole + fraction), int(exponent or 0) - len(fraction)


# -- arrays --------------------------------------------------------------


def _items(context: _Context, value: Any, keyword: str) -> Check:
    """Items after the prefix. In draft-07 this may be ``additionalItems``."""
    node = context.sub(value, keyword)
    prefix = context.schema.get("prefixItems" if keyword == "items" else "items")
    start = len(prefix) if isinstance(prefix, list) else 0

    def check(run: Any, value: Any, path: Any, scope: Any, report: Any, marks: Any) -> bool:
        if not isinstance(value, list):
            return True
        valid = True
        for number in range(start, len(value)):
            if not node.evaluate(run, value[number], (*path, number), scope, report, None):
                valid = False
                if report is None:
                    return False
        if marks is not None:
            marks.items.update(range(start, len(value)))
        return valid

    return check


def _prefix_items(context: _Context, value: Any, keyword: str) -> Check:
    nodes = context.nodes(value, keyword) if value != [] or keyword != "items" else []

    def check(run: Any, value: Any, path: Any, scope: Any, report: Any, marks: Any) -> bool:
        if not isinstance(value, list):
            return True
        valid = True
        for number, (node, item) in enumerate(zip(nodes, value)):  # noqa: B905
            if not node.evaluate(run, item, (*path, number), scope, report, None):
                valid = False
                if report is None:
                    return False
        if marks is not None:
            marks.items.update(range(min(len(nodes), len(value))))
        return valid

    return check


def _items_07(context: _Context, value: Any, keyword: str) -> Check:
    if isinstance(value, list):
        return _prefix_items(context, value, keyword)
    return _items(_Context(context.compiler, context.node, {}, context.pointer), value, keyword)


def _additional_items(context: _Context, value: Any, keyword: str) -> Check | None:
    # Has no meaning unless "items" is a list.
    if not isinstance(context.schema.get("items"), list):
        return None
    return _items(context, value, keyword)


def _contains(context: _Context, value: Any, keyword: str) -> Check:
    node = context.sub(value, "contains")
    low, high = 1, None
    if context.node.resource.dialect == DIALECT_2020:
        low = context.count(context.schema.get("minContains", 1), "minContains")
        if "maxContains" in context.schema:
            high = context.count(context.schema["maxContains"], "maxContains")

    def check(run: Any, value: Any, path: Any, scope: Any, report: Any, marks: Any) -> bool:
        if not isinstance(value, list):
            return True
        matching = [
            number
            for number, item in enumerate(value)
            if node.evaluate(run, item, (*path, number), scope, None, None)
        ]
        if marks is not None:
            marks.items.update(matching)
        if len(matching) >= low and (high is None or len(matching) <= high):
            return True
        if report is not None:
            wanted = f"at least {low}" if len(matching) < low else f"at most {high}"
            message = f"must contain {wanted} matching item(s), has {len(matching)}"
            report.add(path, "contains", message)
        return False

    return check


def _size(context: _Context, value: Any, keyword: str) -> Check:
    """``minItems``, ``maxItems``, ``minProperties`` and ``maxProperties``."""
    limit = context.count(value, keyword)
    kind: type[Any] = list if keyword.endswith("Items") else dict
    noun = "items" if kind is list else "properties"
    is_minimum = keyword.startswith("min")

    def check(run: Any, value: Any, path: Any, scope: Any, report: Any, marks: Any) -> bool:
        if not isinstance(value, kind):
            return True
        if len(value) >= limit if is_minimum else len(value) <= limit:
            return True
        if report is not None:
            bound = "at least" if is_minimum else "at most"
            report.add(path, keyword, f"must have {bound} {limit} {noun}, has {len(value)}")
        return False

    return check


def _unique_items(context: _Context, value: Any, keyword: str) -> Check | None:
    if not isinstance(value, bool):
        raise context.fail("uniqueItems", "true or false")
    if not value:
        return None

    def check(run: Any, value: Any, path: Any, scope: Any, report: Any, marks: Any) -> bool:
        if not isinstance(value, list):
            return True
        seen: dict[Any, int] = {}
        for number, item in enumerate(value):
            key = identity(item)
            if key in seen:
                if report is not None:
                    message = f"items {seen[key]} and {number} are equal: {short(item)}"
                    report.add(path, "uniqueItems", message)
                return False
            seen[key] = number
        return True

    return check


def _unevaluated_items(context: _Context, value: Any, keyword: str) -> Check:
    node = context.sub(value, keyword)

    def check(run: Any, value: Any, path: Any, scope: Any, report: Any, marks: Any) -> bool:
        if not isinstance(value, list):
            return True
        valid = True
        for number, item in enumerate(value):
            if number not in marks.items and not node.evaluate(
                run, item, (*path, number), scope, report, None
            ):
                valid = False
        marks.items.update(range(len(value)))
        return valid

    return check


# -- objects -------------------------------------------------------------


def _properties(context: _Context, value: Any, keyword: str) -> Check:
    nodes = context.named_nodes(value, keyword)

    def check(run: Any, value: Any, path: Any, scope: Any, report: Any, marks: Any) -> bool:
        if not isinstance(value, dict):
            return True
        valid = True
        for name, node in nodes.items():
            if name in value:
                if marks is not None:
                    marks.names.add(name)
                if not node.evaluate(run, value[name], (*path, name), scope, report, None):
                    valid = False
                    if report is None:
                        return False
        return valid

    return check


def _pattern_properties(context: _Context, value: Any, keyword: str) -> Check:
    nodes = context.named_nodes(value, keyword)
    patterns = [(context.pattern(name, keyword), node) for name, node in nodes.items()]

    def check(run: Any, value: Any, path: Any, scope: Any, report: Any, marks: Any) -> bool:
        if not isinstance(value, dict):
            return True
        valid = True
        for name, item in value.items():
            for pattern, node in patterns:
                if pattern.search(name):
                    if marks is not None:
                        marks.names.add(name)
                    if not node.evaluate(run, item, (*path, name), scope, report, None):
                        valid = False
        return valid

    return check


def _additional_properties(context: _Context, value: Any, keyword: str) -> Check:
    node = context.sub(value, keyword)
    known = context.schema.get("properties")
    names = frozenset(known) if isinstance(known, dict) else frozenset()
    others = context.schema.get("patternProperties")
    patterns = [context.pattern(p, keyword) for p in others] if isinstance(others, dict) else []
    forbidden = value is False

    def check(run: Any, value: Any, path: Any, scope: Any, report: Any, marks: Any) -> bool:
        if not isinstance(value, dict):
            return True
        valid = True
        for name, item in value.items():
            if name in names or any(pattern.search(name) for pattern in patterns):
                continue
            if marks is not None:
                marks.names.add(name)
            if forbidden:
                valid = False
                if report is not None:
                    missing = [other for other in names if other not in value]
                    message = f"unknown property {short(name)}{_hint(name, missing, names)}"
                    report.add(path, keyword, message)
            elif not node.evaluate(run, item, (*path, name), scope, report, None):
                valid = False
        return valid

    return check


def _hint(name: str, missing: list[str], known: Iterable[str]) -> str:
    """Suggest what a misspelled property name was meant to be."""
    from difflib import get_close_matches

    lowered = {other.lower().replace("-", "_"): other for other in missing}
    close = get_close_matches(name.lower().replace("-", "_"), lowered, 1, 0.6)
    if close:
        return f"; did you mean {short(lowered[close[0]])}?"
    if not known:
        return "; no properties are allowed"
    return f"; allowed are {', '.join(short(other) for other in sorted(known)[:20])}"


def _required(context: _Context, value: Any, keyword: str) -> Check:
    names = context.names(value, keyword)

    def check(run: Any, value: Any, path: Any, scope: Any, report: Any, marks: Any) -> bool:
        if not isinstance(value, dict):
            return True
        missing = [name for name in names if name not in value]
        if missing and report is not None:
            for name in missing:
                report.add(path, keyword, f"missing required property {short(name)}")
        return not missing

    return check


def _property_names(context: _Context, value: Any, keyword: str) -> Check:
    node = context.sub(value, keyword)

    def check(run: Any, value: Any, path: Any, scope: Any, report: Any, marks: Any) -> bool:
        if not isinstance(value, dict):
            return True
        valid = True
        for name in value:
            if not node.evaluate(run, name, path, scope, None, None):
                valid = False
                if report is not None:
                    report.add(path, keyword, f"the property name {short(name)} is not allowed")
        return valid

    return check


def _dependencies(context: _Context, value: Any, keyword: str) -> Check:
    """Draft-07's ``dependencies`` and its two successors."""
    if not isinstance(value, dict):
        raise context.fail(keyword, "an object")
    names: dict[str, list[str]] = {}
    nodes: dict[str, _Node] = {}
    for name, needed in value.items():
        if isinstance(needed, list) and keyword != "dependentSchemas":
            names[name] = context.names(needed, keyword)
        elif keyword == "dependentRequired":
            raise context.fail(keyword, "an object with lists of names")
        else:
            nodes[name] = context.sub(needed, keyword, name)

    def check(run: Any, value: Any, path: Any, scope: Any, report: Any, marks: Any) -> bool:
        if not isinstance(value, dict):
            return True
        valid = True
        for name, needed in names.items():
            if name not in value:
                continue
            for other in needed:
                if other not in value:
                    valid = False
                    if report is not None:
                        message = f"{short(name)} also requires the property {short(other)}"
                        report.add(path, keyword, message)
        for name, node in nodes.items():
            if name in value and not _in_place(node, run, value, path, scope, report, marks):
                valid = False
        return valid

    return check


def _unevaluated_properties(context: _Context, value: Any, keyword: str) -> Check:
    node = context.sub(value, keyword)

    def check(run: Any, value: Any, path: Any, scope: Any, report: Any, marks: Any) -> bool:
        if not isinstance(value, dict):
            return True
        valid = True
        for name, item in value.items():
            if name not in marks.names and not node.evaluate(
                run, item, (*path, name), scope, report, None
            ):
                valid = False
        marks.names.update(value)
        return valid

    return check


# The order matters: "type" comes first because it gives the best message, and
# the unevaluated... keywords come last because they build on the others.
_COMMON: dict[str, Callable[[_Context, Any, str], Check | None]] = {
    "$ref": _reference,
    "type": _type,
    "enum": _enum,
    "const": _const,
    "minLength": _length,
    "maxLength": _length,
    "pattern": _pattern,
    "format": _format,
    "minimum": _bound,
    "maximum": _bound,
    "exclusiveMinimum": _bound,
    "exclusiveMaximum": _bound,
    "multipleOf": _multiple_of,
    "minItems": _size,
    "maxItems": _size,
    "uniqueItems": _unique_items,
    "contains": _contains,
    "required": _required,
    "minProperties": _size,
    "maxProperties": _size,
    "properties": _properties,
    "patternProperties": _pattern_properties,
    "additionalProperties": _additional_properties,
    "propertyNames": _property_names,
    "allOf": _all_of,
    "anyOf": _any_of,
    "oneOf": _one_of,
    "not": _not,
    "if": _if,
}
_KEYWORDS_2020 = {
    **_COMMON,
    "$dynamicRef": _reference,
    "prefixItems": _prefix_items,
    "items": _items,
    "dependencies": _dependencies,
    "dependentRequired": _dependencies,
    "dependentSchemas": _dependencies,
    "unevaluatedItems": _unevaluated_items,
    "unevaluatedProperties": _unevaluated_properties,
}
_KEYWORDS_07 = {
    **_COMMON,
    "items": _items_07,
    "additionalItems": _additional_items,
    "dependencies": _dependencies,
}


# -- values --------------------------------------------------------------


def type_name(value: Any) -> str:
    """The JSON Schema type of a value. Whole floats count as numbers here."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, dict):
        return "object"
    return "array"


def identity(value: Any) -> Any:
    """A hashable form in which two values are equal if JSON says so.

    In Python ``True == 1``, which is wrong here, and ``1 == 1.0``, which is
    right.
    """
    if isinstance(value, bool):
        return (bool, value)
    if isinstance(value, dict):
        return frozenset((name, identity(item)) for name, item in value.items())
    if isinstance(value, (list, tuple)):
        return (list, *(identity(item) for item in value))
    return value


def short(value: Any) -> str:
    """JSON text of a value, shortened for messages."""
    text = json.dumps(value, ensure_ascii=False, default=str)
    return text if len(text) <= 60 else text[:45] + "..." + text[-10:]


def describe(value: Any) -> str:
    """A value with its type, such as ``string "abc"``."""
    name = type_name(value)
    if name in ("null", "object", "array"):
        return name
    return f"{name} {short(value)}"


def _join(base: str, reference: str) -> str:
    """Resolve a URI reference. Avoids importing urllib in the usual case."""
    if reference.startswith("#"):
        return base + reference
    if not base:
        return reference
    from urllib.parse import urljoin

    joined = urljoin(base, reference)
    if joined == reference and "://" not in reference and "/" in base:
        # urljoin does not resolve against schemes it does not know.
        scheme, separator, rest = base.partition("://")
        if separator:
            return scheme + urljoin("http://" + rest, reference)[4:]
    return joined
