"""Hallway: a local-first Model Context Protocol (MCP) server framework for phones.

Importing this package is deliberately cheap. Public names are loaded the first
time they are used, because on a phone every module that is imported "just in
case" costs start-up time and memory that the language model needs more.
"""

from __future__ import annotations

__version__ = "0.1.0"

TYPE_CHECKING = False
if TYPE_CHECKING:
    from .errors import (
        ConfigError as ConfigError,
        HallwayError as HallwayError,
        LifecycleError as LifecycleError,
        RpcError as RpcError,
    )
    from .registry.definitions import DefinitionError as DefinitionError
    from .registry.folder import Folder as Folder
    from .registry.registry import Entry as Entry, Registry as Registry
    from .server.core import Limits as Limits, Server as Server

_EXPORTS = {
    "ConfigError": "hallway.errors",
    "DefinitionError": "hallway.registry.definitions",
    "Entry": "hallway.registry.registry",
    "Folder": "hallway.registry.folder",
    "HallwayError": "hallway.errors",
    "LifecycleError": "hallway.errors",
    "Limits": "hallway.server.core",
    "Registry": "hallway.registry.registry",
    "RpcError": "hallway.errors",
    "Server": "hallway.server.core",
}

__all__ = ["__version__", *_EXPORTS]  # noqa: PLE0604


def __getattr__(name: str) -> object:
    module = _EXPORTS.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from importlib import import_module

    value = getattr(import_module(module), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(_EXPORTS))
