"""Finding out whether a new version of a definition breaks its users.

Changes are ranked like in semantic versioning:

* *patch*: only texts changed.
* *minor*: everything that worked before still works.
* *major*: a call that was correct may now fail, a result may look different,
  or a tool has become more dangerous than it claimed to be.
"""

from __future__ import annotations

TYPE_CHECKING = False
if TYPE_CHECKING:
    from typing import Any

PATCH, MINOR, MAJOR = 0, 1, 2

FIRST_VERSION = "1.0.0"


class Change:
    __slots__ = ("level", "message")

    def __init__(self, level: int, message: str) -> None:
        self.level = level
        self.message = message

    def __repr__(self) -> str:
        return f"<Change {('patch', 'minor', 'major')[self.level]}: {self.message}>"


def next_version(version: str, changes: list[Change]) -> str:
    numbers = [int(part) for part in version.split(".")]
    level = max((change.level for change in changes), default=PATCH)
    place = 2 - level  # major is the first number
    numbers[place] += 1
    numbers[place + 1 :] = [0] * (2 - place)
    return ".".join(map(str, numbers))


def compare(kind: str, old: dict[str, Any], new: dict[str, Any]) -> list[Change]:
    """What changed from one version of a definition to the next."""
    changes: list[Change] = []
    if kind == "tool":
        changes += _inputs(old["inputSchema"], new["inputSchema"])
        changes += _outputs(old.get("outputSchema"), new.get("outputSchema"))
        changes += _behaviour(old.get("annotations", {}), new.get("annotations", {}))
    elif kind == "prompt":
        changes += _arguments(old.get("arguments", []), new.get("arguments", []))
    elif old.get("mimeType") != new.get("mimeType"):
        change = f"the type changed from {old.get('mimeType')} to {new.get('mimeType')}"
        changes.append(Change(MAJOR, change))
    compared = {"inputSchema", "outputSchema", "arguments", "mimeType"}
    for field in dict.fromkeys([*old, *new]):
        if field not in compared and old.get(field) != new.get(field):
            changes.append(Change(PATCH, f"{field} changed"))
    return changes


def _inputs(old: Any, new: Any) -> list[Change]:
    if old == new:
        return []
    reasons = narrowed(old, new)
    if reasons:
        return [Change(MAJOR, f"input: {reason}") for reason in reasons]
    # The other way round tells additions from mere rewording.
    if not narrowed(new, old) and old.get("properties", {}).keys() == (
        new.get("properties", {}).keys()
    ):
        return [Change(PATCH, "input: only texts changed")]
    added = [name for name in new.get("properties", {}) if name not in old.get("properties", {})]
    detail = f"new optional {', '.join(added)}" if added else "accepts more than before"
    return [Change(MINOR, f"input: {detail}")]


def _outputs(old: Any, new: Any) -> list[Change]:
    if old == new:
        return []
    if old is None:
        return [Change(MINOR, "output: is now described")]
    if new is None:
        return [Change(MAJOR, "output: is no longer described")]
    # Whoever reads the output must understand everything it may contain now.
    reasons = narrowed(new, old)
    if reasons:
        return [Change(MAJOR, f"output: may be different ({reason})") for reason in reasons]
    return [Change(MINOR, "output: is described more precisely")]


# What to assume about a tool that says nothing, and which value is the
# harmless one. The assumptions come from the specification.
_HINTS = {
    "readOnlyHint": (False, True, "may now change things"),
    "destructiveHint": (True, False, "may now destroy things"),
    "idempotentHint": (False, True, "should no longer be repeated"),
    "openWorldHint": (True, False, "may now reach beyond this device"),
}


def _behaviour(old: dict[str, Any], new: dict[str, Any]) -> list[Change]:
    hints = dict(_HINTS)
    if new.get("readOnlyHint"):  # these two then mean nothing
        del hints["destructiveHint"], hints["idempotentHint"]
    return [
        Change(MAJOR, f"the tool {message}")
        for hint, (default, harmless, message) in hints.items()
        if old.get(hint, default) == harmless and new.get(hint, default) != harmless
    ]


def _arguments(old: list[dict[str, Any]], new: list[dict[str, Any]]) -> list[Change]:
    before = {argument["name"]: argument for argument in old}
    after = {argument["name"]: argument for argument in new}
    changes = [
        Change(MAJOR, f"the argument {name} was removed") for name in before if name not in after
    ]
    for name, argument in after.items():
        required = argument.get("required", False)
        if name not in before:
            what = "required" if required else "optional"
            changes.append(Change(MAJOR if required else MINOR, f"new {what} argument {name}"))
        elif required and not before[name].get("required", False):
            changes.append(Change(MAJOR, f"the argument {name} is now required"))
        elif argument != before[name]:
            level = PATCH if required == before[name].get("required", False) else MINOR
            changes.append(Change(level, f"the argument {name} changed"))
    return changes


# -- comparing schemas ---------------------------------------------------

_TYPES = {"null", "boolean", "object", "array", "number", "string", "integer"}
_ANNOTATIONS = {
    *("title", "description", "default", "examples", "deprecated", "readOnly", "writeOnly"),
    *("$comment", "$schema", "$id", "$defs", "definitions", "x-mcp-header"),
}
_LOWER = ("minimum", "exclusiveMinimum", "minLength", "minItems", "minProperties", "minContains")
_UPPER = ("maximum", "exclusiveMaximum", "maxLength", "maxItems", "maxProperties", "maxContains")
_COMPARED = {
    *("type", "enum", "const", "properties", "required", "additionalProperties", "items"),
    *("anyOf", "oneOf", "allOf", "$ref"),
    *_LOWER,
    *_UPPER,
}


def narrowed(old: Any, new: Any) -> list[str]:
    """Reasons why ``new`` might refuse something that ``old`` accepts.

    An empty list means that it accepts at least as much. Changes that are too
    complicated to judge count as reasons.
    """
    return _Comparison(old, new).run(old, new, "", 0)


class _Comparison:
    def __init__(self, old: Any, new: Any) -> None:
        self.roots = (old, new)

    def resolve(self, schema: Any, root: Any) -> Any:
        """Follow references within the document."""
        for _ in range(10):
            if not isinstance(schema, dict) or set(schema) - _ANNOTATIONS != {"$ref"}:
                break
            reference = schema["$ref"]
            if not reference.startswith("#/"):
                break
            target = root
            for step in reference[2:].split("/"):
                key = step.replace("~1", "/").replace("~0", "~")
                if not isinstance(target, dict) or key not in target:
                    return schema
                target = target[key]
            schema = target
        return schema

    def run(self, old: Any, new: Any, path: str, depth: int) -> list[str]:
        old = self.resolve(old, self.roots[0])
        new = self.resolve(new, self.roots[1])
        if old == new or new is True or old is False:
            return []
        where = path or "the value"
        if new is False:
            return [f"{where} is no longer allowed"]
        if depth > 20:
            return [f"{where} changed"]
        old = {} if old is True else old
        reasons: list[str] = []

        def inner(old: Any, new: Any, name: str) -> list[str]:
            return self.run(old, new, f"{path}.{name}" if path else name, depth + 1)

        types = _types(old) - _types(new)
        if "integer" in types and "number" in _types(new):
            types.discard("integer")
        if types:
            expected = " or ".join(sorted(_types(new)))
            reasons.append(f"{where} must now be {expected}")
        for keyword in ("enum", "const"):
            if keyword in new:
                allowed = new["enum"] if keyword == "enum" else [new["const"]]
                before = old.get("enum", [old["const"]] if "const" in old else None)
                if before is None:
                    reasons.append(f"{where} is now limited to {', '.join(map(str, allowed))}")
                    continue
                lost = [str(value) for value in before if value not in allowed]
                if lost:
                    reasons.append(f"{where} no longer allows {', '.join(lost)}")
        for keywords, sign in ((_LOWER, 1), (_UPPER, -1)):
            for keyword in keywords:
                if keyword in new and (
                    keyword not in old or (new[keyword] - old[keyword]) * sign > 0
                ):
                    reasons.append(f"{keyword} of {where} is now {new[keyword]}")
        reasons += self._objects(old, new, where, inner)
        if new.get("items", True) is not True:
            reasons += inner(old.get("items", True), new["items"], "items")
        reasons += self._combinations(old, new, path, where, depth)
        for keyword in new.keys() - _ANNOTATIONS - _COMPARED:
            if old.get(keyword) != new[keyword]:
                reasons.append(f"{keyword} of {where} changed")
        return reasons

    def _objects(self, old: Any, new: Any, where: str, inner: Any) -> list[str]:
        reasons = []
        before, after = old.get("properties", {}), new.get("properties", {})
        required = [name for name in new.get("required", ()) if name not in old.get("required", ())]
        for name in required:
            what = "is now required" if name in before else "is new and required"
            reasons.append(f"{name} {what}")
        for name, schema in before.items():
            if name in after:
                reasons += inner(schema, after[name], name)
            else:
                reasons.append(f"{name} was removed")
        extra = new.get("additionalProperties", True)
        if extra is not True and old.get("additionalProperties", True) != extra:
            if extra is False:
                reasons.append(f"{where} no longer allows unknown properties")
            else:
                reasons += inner(old.get("additionalProperties", True), extra, "*")
        return reasons

    def _combinations(self, old: Any, new: Any, path: str, where: str, depth: int) -> list[str]:
        for keyword in ("anyOf", "oneOf"):
            if keyword not in new or old.get(keyword) == new[keyword]:
                continue
            rest = {key: value for key, value in old.items() if key != keyword}
            for option in old.get(keyword, [rest]):
                if all(self.run(option, choice, path, depth + 1) for choice in new[keyword]):
                    return [f"{where} no longer allows one of its forms"]
        for part in new.get("allOf", ()):
            if part not in old.get("allOf", ()) and self.run(old, part, path, depth + 1):
                return [f"allOf of {where} changed"]
        if "$ref" in new and old.get("$ref") != new["$ref"]:
            return [f"{where} changed"]
        return []


def _types(schema: Any) -> set[str]:
    declared = schema.get("type")
    if declared is None:
        return set(_TYPES)
    return {declared} if isinstance(declared, str) else set(declared)
