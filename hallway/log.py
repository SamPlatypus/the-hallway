"""A very small logger.

Python's ``logging`` module adds about 20 ms and 4 MB to start-up on a phone,
so Hallway does not import it. Messages go to stderr, which every MCP client
treats as free-form log output (stdout carries the protocol). An application
that embeds Hallway can redirect them with :func:`configure`, for example into
its own ``logging`` setup.
"""

from __future__ import annotations

import sys
import time

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable
    from typing import Any

    #: Receives (level, component, message).
    Sink = Callable[[str, str, str], None]

LEVELS = {"debug": 10, "info": 20, "warning": 30, "error": 40, "off": 100}


def _stderr_sink(level: str, component: str, message: str) -> None:
    stream = sys.stderr
    if stream is None:  # an app without a console
        return
    clock = time.strftime("%H:%M:%S")
    try:
        # One write per message, so lines from different threads do not mix.
        stream.write(f"{clock} {level:<7} {component}: {message}\n")
        stream.flush()
    except (OSError, ValueError):
        pass  # the terminal is gone; logging must never break the server


class _Settings:
    threshold = LEVELS["info"]
    sink: Any = staticmethod(_stderr_sink)


def configure(level: str | None = None, sink: Sink | None = None) -> None:
    """Set the lowest level that is reported and, optionally, where it goes."""
    if level is not None:
        if level not in LEVELS:
            raise ValueError(f"unknown log level {level!r}; use one of {', '.join(LEVELS)}")
        _Settings.threshold = LEVELS[level]
    if sink is not None:
        _Settings.sink = staticmethod(sink)


def reset() -> None:
    """Back to the defaults: level ``info``, written to stderr."""
    _Settings.threshold = LEVELS["info"]
    _Settings.sink = staticmethod(_stderr_sink)


def enabled(level: str) -> bool:
    return LEVELS[level] >= _Settings.threshold


class Logger:
    """Writes messages for one component."""

    __slots__ = ("component",)

    def __init__(self, component: str) -> None:
        self.component = component

    def _emit(self, level: str, message: str, args: tuple[object, ...]) -> None:
        if LEVELS[level] < _Settings.threshold:
            return
        text = message % args if args else message
        try:
            _Settings.sink(level, self.component, text)
        except Exception:
            _stderr_sink(level, self.component, text)

    def debug(self, message: str, *args: object) -> None:
        self._emit("debug", message, args)

    def info(self, message: str, *args: object) -> None:
        self._emit("info", message, args)

    def warning(self, message: str, *args: object) -> None:
        self._emit("warning", message, args)

    def error(self, message: str, *args: object) -> None:
        self._emit("error", message, args)

    def exception(self, message: str, *args: object) -> None:
        """Report the exception being handled: one line, or a traceback at ``debug``."""
        exc = sys.exc_info()[1]
        text = message % args if args else message
        if exc is None:
            self._emit("error", text, ())
            return
        if enabled("debug"):
            import traceback

            detail = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
            self._emit("error", f"{text}\n{detail.rstrip()}", ())
            return
        where = ""
        tb = exc.__traceback__
        while tb is not None and tb.tb_next is not None:
            tb = tb.tb_next
        if tb is not None:
            code = tb.tb_frame.f_code
            where = f" at {code.co_filename}:{tb.tb_lineno}"
        self._emit("error", f"{text}: {type(exc).__name__}: {exc}{where}", ())


def get(component: str) -> Logger:
    return Logger(component)
