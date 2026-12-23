"""Addresses (RFC 3986): writing them the same way every time, and file names.

``urllib.parse`` has similar functions, but it takes longer to import than
everything else that is needed to read a resource.
"""

from __future__ import annotations

import re

UNRESERVED = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~")
RESERVED = frozenset(":/?#[]@!$&'()*+,;=")

#: Longer ones are refused. Most programs cannot handle those anyway.
MAX_LENGTH = 4096

_SCHEME = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*:")
_UNUSUAL = re.compile(r"%([0-9A-Fa-f]{2})|[^A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=]")
_tables: dict[frozenset[str], list[str]] = {}


def quote(text: str, safe: frozenset[str] = UNRESERVED) -> str:
    """Write every character that is not ``safe`` as ``%`` and its number."""
    if safe.issuperset(text):
        return text
    table = _tables.get(safe)
    if table is None:
        table = [chr(n) if chr(n) in safe else f"%{n:02X}" for n in range(256)]
        _tables[safe] = table
    # File names may contain bytes that are not text. Python keeps those as
    # "surrogates", and they become the same bytes again.
    return "".join([table[byte] for byte in text.encode("utf-8", "surrogateescape")])


def unquote(text: str, errors: str = "replace") -> str:
    """The opposite of :func:`quote`."""
    if "%" not in text:
        return text
    first, *others = text.encode("utf-8", "surrogateescape").split(b"%")
    parts = [first]
    for part in others:
        try:
            parts.append(bytes((int(part[:2], 16),)) + part[2:])
        except ValueError:  # not a number, so it is just a percent sign
            parts.append(b"%" + part)
    return b"".join(parts).decode("utf-8", errors)


def normalize(uri: str) -> str:
    """The usual way to write an address.

    Clients, and above all language models, write the same address in more than
    one way: with a space instead of ``%20``, or with ``%7E`` instead of ``~``.
    """

    def usual(match: re.Match[str]) -> str:
        if match[1] is None:
            return quote(match[0])
        character = chr(int(match[1], 16))
        return character if character in UNRESERVED else match[0].upper()

    text = _UNUSUAL.sub(usual, uri.strip())
    scheme = _SCHEME.match(text)
    return text if scheme is None else scheme[0].lower() + text[scheme.end() :]


def has_scheme(text: str) -> bool:
    """Whether a text begins like an address, and not like a path."""
    return _SCHEME.match(text) is not None


_IN_PATHS = UNRESERVED | frozenset("/!$&'()*+,;=:@")


def from_path(path: str) -> str:
    """The ``file:`` address of an absolute path."""
    return "file://" + quote(path, _IN_PATHS)


def to_path(uri: str) -> str | None:
    """The path in a ``file:`` address. None if it is something else."""
    if uri[:5].lower() != "file:":
        return None
    rest = uri[5:].partition("?")[0].partition("#")[0]
    if rest.startswith("//"):
        host, slash, rest = rest[2:].partition("/")
        if host.lower() not in ("", "localhost"):
            return None  # on another machine
        rest = slash + rest
    path = unquote(rest, "surrogateescape")
    return path if path.startswith("/") and "\0" not in path else None


def parameters(uri: str) -> dict[str, str]:
    """What follows after the question mark."""
    found = {}
    for pair in uri.partition("#")[0].partition("?")[2].split("&"):
        name, _, value = pair.partition("=")
        if name:
            found[unquote(name)] = unquote(value.replace("+", " "))
    return found
