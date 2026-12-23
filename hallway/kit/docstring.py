"""Descriptions from docstrings, so that nothing has to be written twice."""

from __future__ import annotations

import re

_SECTION = re.compile(
    r"(args|arguments|parameters|params|returns?|yields?|raises|examples?|notes?|see also"
    r"|warnings?|todo)\s*:?\s*",
    re.IGNORECASE,
)
_PARAMETER_SECTIONS = ("args", "arguments", "parameters", "params")
#: ``name: text`` or ``name (type): text``
_ENTRY = re.compile(r"\*{0,2}(\w+)\s*(?:\([^)]*\))?\s*:\s*(.*)")
#: ``:param name: text`` or ``:param type name: text``
_FIELD = re.compile(r":(\w+)((?:\s+[^\s:]+)*)\s*:\s*(.*)")
_LIST_ITEM = re.compile(r"([-*+•]|\d+[.)])\s")


def parse(docstring: str | None) -> tuple[str, dict[str, str]]:
    """Return the description and the text for each parameter.

    Understands the styles of Google (``Args:``) and Sphinx (``:param x:``).
    Other sections, such as ``Returns:``, are left out: a language model reads
    the description of every tool with every message, so it should be short.
    """
    description: list[str] = []
    parameters: dict[str, str] = {}
    section = ""
    indent = 0
    current = ""
    for line in _clean(docstring or ""):
        text = line.strip()
        depth = len(line) - len(line.lstrip())
        field = _FIELD.fullmatch(text) if depth == 0 else None
        if field is not None:
            section, current = "field", ""
            words = field[2].split()
            if field[1] == "param" and words:
                current = words[-1]
                parameters[current] = field[3]
        elif depth == 0 and text and _is_section(text, section):
            section, current, indent = text.rstrip(": ").lower(), "", 0
        elif not section:
            description.append(line)
        elif not text:
            continue
        elif section == "field":
            if current:
                parameters[current] += " " + text
        elif section in _PARAMETER_SECTIONS:
            entry = _ENTRY.fullmatch(text)
            indent = indent or depth
            if entry is not None and depth <= indent:
                current = entry[1]
                parameters[current] = entry[2]
            elif current:
                parameters[current] += " " + text
    return _join(description), {name: text.strip() for name, text in parameters.items()}


def _is_section(text: str, section: str) -> bool:
    if _SECTION.fullmatch(text) is None:
        return False
    # Without a colon it is a heading only if a section came before. "Notes"
    # alone could be all that somebody writes about a tool.
    return text.endswith(":") or bool(section)


def _clean(docstring: str) -> list[str]:
    """Remove the indentation, like ``inspect.cleandoc``, which is slow to import."""
    lines = docstring.expandtabs().split("\n")
    margins = [len(line) - len(line.lstrip()) for line in lines[1:] if line.strip()]
    margin = min(margins, default=0)
    cleaned = [lines[0].strip(), *(line[margin:].rstrip() for line in lines[1:])]
    while cleaned and not cleaned[0]:
        cleaned.pop(0)
    while cleaned and not cleaned[-1]:
        cleaned.pop()
    return cleaned


def _join(lines: list[str]) -> str:
    """Undo line breaks inside paragraphs, which only cost a model tokens."""
    joined: list[str] = []
    for line in lines:
        previous = joined[-1] if joined else ""
        if line and previous and line[0] != " " and not _LIST_ITEM.match(line):
            joined[-1] = f"{previous} {line}"
        elif line or previous:
            joined.append(line)
    return "\n".join(joined).strip()
