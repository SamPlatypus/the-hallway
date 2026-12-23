"""Texts about failures: one line for the model, the details for the log."""

from __future__ import annotations

import os

from ..errors import ToolError

_FRAMEWORK = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def explain(exc: BaseException) -> str:
    """What went wrong, in one line that a language model can react to."""
    if isinstance(exc, ToolError):
        return str(exc)
    if isinstance(exc, SystemExit):
        return "It ended itself (sys.exit) instead of returning something."
    if isinstance(exc, SyntaxError) and exc.lineno is not None and exc.filename:
        name = os.path.basename(exc.filename)
        return f"{type(exc).__name__} in line {exc.lineno} of {name}: {exc.msg}"
    text = str(exc)
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__


def duration(seconds: float | None) -> str:
    """A length of time in words."""
    return "1 second" if seconds == 1 else f"{seconds or 0:g} seconds"


def trace(exc: BaseException) -> str:
    """The traceback, without the part of this framework that comes first."""
    import traceback

    tb = exc.__traceback__
    while tb is not None and tb.tb_frame.f_code.co_filename.startswith((_FRAMEWORK, "<frozen")):
        tb = tb.tb_next
    try:
        return "".join(traceback.format_exception(type(exc), exc, tb)).rstrip()
    except Exception:  # an exception may have a __str__ that fails
        return type(exc).__name__
