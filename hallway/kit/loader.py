"""Loading plugin files."""

from __future__ import annotations

import os
import sys
import time

TYPE_CHECKING = False
if TYPE_CHECKING:
    from types import ModuleType
    from typing import Any

#: Changes within this time may not be visible in the file's time stamp.
_FRESH_SECONDS = 3


def load_module(path: str, name: str) -> ModuleType:
    """Import a plugin: a Python file, or a directory with ``__init__.py``."""
    import importlib.util

    package = os.path.isdir(path)
    file = os.path.join(path, "__init__.py") if package else path
    spec = importlib.util.spec_from_file_location(
        name, file, submodule_search_locations=[path] if package else None
    )
    if spec is None or spec.loader is None:
        raise ImportError(f"{path} is not a Python file")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    # Python recognises outdated bytecode by the source's size and its time in
    # whole seconds. While somebody is editing the file, that is not enough.
    before = sys.dont_write_bytecode
    if package or time.time() - os.stat(file).st_mtime < _FRESH_SECONDS:
        sys.dont_write_bytecode = True
    try:
        spec.loader.exec_module(module)
    except BaseException:
        del sys.modules[name]
        raise
    finally:
        sys.dont_write_bytecode = before
    return module


def module_name(path: str) -> str:
    """A name that cannot be mistaken for that of another module."""
    stem = os.path.splitext(os.path.basename(path))[0]
    return "hallway_plugin_" + "".join(c if c.isalnum() else "_" for c in stem)


def read_needs(path: str) -> Any:
    """The value of ``NEEDS`` in a plugin, without running it.

    What a plugin may do has to be known before its first line runs.
    """
    import ast

    file = os.path.join(path, "__init__.py") if os.path.isdir(path) else path
    with open(file, "rb") as source:
        tree = ast.parse(source.read(), os.path.basename(file))
    for node in tree.body:
        if isinstance(node, ast.Assign):
            targets: list[Any] = node.targets
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets = [node.target]
        else:
            continue
        if any(isinstance(target, ast.Name) and target.id == "NEEDS" for target in targets):
            try:
                return ast.literal_eval(node.value)  # type: ignore[arg-type]
            except ValueError:
                raise ValueError(
                    f"line {node.lineno}: NEEDS must be written out, without names or calculations"
                ) from None
    return {}
