"""Checking what goes into a tool and what comes out."""

from __future__ import annotations

from .. import log
from ..errors import ToolError

TYPE_CHECKING = False
if TYPE_CHECKING:
    from typing import Any

    from ..registry.registry import Entry

_log = log.get("tools")


def check_arguments(
    entry: Entry, arguments: dict[str, Any], *, repair: bool = True, what: str = "The arguments"
) -> dict[str, Any]:
    """Return the arguments if they match the schema, possibly after a repair.

    Raises :class:`ToolError` with everything that is wrong, so that a model
    can correct all of it at once. ``what`` is what the message calls them.
    """
    schema = entry.schema("inputSchema")
    problems = schema.problems(arguments)
    if problems and repair:
        from .repair import repair as repaired_version

        repaired = repaired_version(arguments, entry.definition["inputSchema"])
        if repaired != arguments:
            problems = schema.problems(repaired)
            if not problems:
                _log.debug("%s: repaired the arguments %s", entry.key, arguments)
                return repaired
    if problems:
        lines = "\n".join(f"- {problem}" for problem in problems)
        raise ToolError(f"{what} for {entry.key} are not right:\n{lines}")
    return arguments


def check_result(entry: Entry, result: dict[str, Any]) -> None:
    """Make sure that a tool keeps the promise of its output schema."""
    if "outputSchema" not in entry.definition or result.get("isError"):
        return
    problems = entry.schema("outputSchema").problems(result.get("structuredContent"))
    if problems:
        _log.warning("%s returned something else than promised: %s", entry.key, problems[0])
        raise ToolError(f"{entry.key} returned something else than it promises: {problems[0]}")
