"""What tools return: text, images, sound, files, structured data.

Most tools simply return a Python value, and :func:`to_result` does the rest.
"""

from __future__ import annotations

import json
import os
import re

from ..device.paths import expand_path
from .reply import DATA, Reply

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Iterable
    from typing import Any

    PathLike = str | os.PathLike[str]

_MAX_DEPTH = 80
#: What to do about a text that is too long.
_HINT = " Ask for a smaller part."
#: Halves of surrogate pairs. They are not text, and most clients refuse them.
_HALF_PAIRS = re.compile("[\ud800-\udfff]")


class Content:
    """One piece of a result.

    ``audience`` says who it is for (``"user"``, ``"assistant"`` or both), and
    ``priority`` how important it is, from 0 to 1. Clients may ignore both.
    """

    def __init__(
        self, *, audience: str | Iterable[str] | None = None, priority: float | None = None
    ) -> None:
        self.annotations: dict[str, Any] = {}
        if audience is not None:
            self.annotations["audience"] = (
                [audience] if isinstance(audience, str) else list(audience)
            )
        if priority is not None:
            self.annotations["priority"] = priority

    def to_dict(self) -> dict[str, Any]:
        """The form that is sent to the client."""
        block = self._block()
        if self.annotations:
            block["annotations"] = self.annotations
        return block

    def _block(self) -> dict[str, Any]:
        raise NotImplementedError


class Text(Content):
    def __init__(self, text: str, **options: Any) -> None:
        super().__init__(**options)
        self.text = text

    def _block(self) -> dict[str, Any]:
        return {"type": "text", "text": self.text}


class _Media(Content):
    """Binary data, given as bytes or as the path of a file."""

    kind = ""
    #: How files of the known types begin.
    signatures: tuple[tuple[bytes, str], ...] = ()

    def __init__(
        self, source: bytes | PathLike, mime_type: str | None = None, **options: Any
    ) -> None:
        super().__init__(**options)
        if isinstance(source, (bytes, bytearray, memoryview)):
            self.data = bytes(source)
        else:
            with open(expand_path(os.fspath(source)), "rb") as file:
                self.data = file.read()
        self.mime_type = mime_type or self._recognise()

    def _recognise(self) -> str:
        for start, mime_type in self.signatures:
            if self.data.startswith(start):
                return mime_type
        if self.data[:4] == b"RIFF" and self.data[8:12] in (b"WEBP", b"WAVE"):
            return "image/webp" if self.data[8:12] == b"WEBP" else "audio/wav"
        if self.data[4:8] == b"ftyp":
            return "image/avif" if self.data[8:12] == b"avif" else "audio/mp4"
        raise ValueError(f"unknown format; pass mime_type to {type(self).__name__}")

    def _block(self) -> dict[str, Any]:
        return {"type": self.kind, "data": _base64(self.data), "mimeType": self.mime_type}


class Image(_Media):
    """An image. PNG, JPEG, GIF, WebP and AVIF are recognised by themselves."""

    kind = "image"
    signatures = (
        (b"\x89PNG", "image/png"),
        (b"\xff\xd8\xff", "image/jpeg"),
        (b"GIF8", "image/gif"),
    )


class Audio(_Media):
    """A sound. WAV, MP3, Ogg, FLAC and M4A are recognised by themselves."""

    kind = "audio"
    signatures = (
        (b"OggS", "audio/ogg"),
        (b"fLaC", "audio/flac"),
        (b"ID3", "audio/mpeg"),
        (b"\xff\xfb", "audio/mpeg"),
        (b"\xff\xf3", "audio/mpeg"),
    )


class Link(Content):
    """Points to a resource that the client can read if it wants to."""

    def __init__(
        self,
        uri: str,
        name: str | None = None,
        *,
        title: str | None = None,
        description: str | None = None,
        mime_type: str | None = None,
        size: int | None = None,
        **options: Any,
    ) -> None:
        super().__init__(**options)
        self.fields = {
            "uri": uri,
            "name": name or uri.rstrip("/").rpartition("/")[2] or uri,
            "title": title,
            "description": description,
            "mimeType": mime_type,
            "size": size,
        }

    def _block(self) -> dict[str, Any]:
        known = {key: value for key, value in self.fields.items() if value is not None}
        return {"type": "resource_link", **known}


class Embedded(Content):
    """The content of a resource, together with its address."""

    def __init__(
        self, uri: str, content: str | bytes, mime_type: str | None = None, **options: Any
    ) -> None:
        super().__init__(**options)
        self.uri = uri
        self.content = content
        self.mime_type = mime_type

    def _block(self) -> dict[str, Any]:
        resource: dict[str, Any] = {"uri": self.uri}
        if self.mime_type is not None:
            resource["mimeType"] = self.mime_type
        if isinstance(self.content, bytes):
            resource["blob"] = _base64(self.content)
        else:
            resource["text"] = self.content
        return {"type": "resource", "resource": resource}


class Result:
    """Full control over a tool's result.

    ``content`` is what a model reads: text, :class:`Content` or a list of
    them. ``data`` is the same in a form that programs can use. If only
    ``data`` is given, the model reads that as JSON.
    """

    def __init__(
        self,
        content: Any = None,
        *,
        data: Any = None,
        error: bool = False,
        meta: dict[str, Any] | None = None,
    ) -> None:
        self.content = content
        self.data = data
        self.error = error
        self.meta = meta


def to_result(value: Any, *, structured: bool, with_data: bool = False) -> dict[str, Any]:
    """Turn what a tool returned into a ``CallToolResult``.

    ``structured`` says that the tool has declared what its data looks like.
    """
    if isinstance(value, Result):
        result: dict[str, Any] = {}
        if value.data is not None or (structured and not value.error):
            data = plain(value.data)
            result["structuredContent"] = data
            result["content"] = blocks(data if value.content is None else value.content)
        else:
            result["content"] = blocks(value.content)
        result["isError"] = value.error
        if value.meta:
            result["_meta"] = plain(value.meta)
        return result
    if structured:
        data = plain(value)
        return {"content": blocks(data), "structuredContent": data, "isError": False}
    result = {"content": blocks(value), "isError": False}
    if with_data and isinstance(value, Reply) and isinstance(value.data, (list, dict)):
        result[DATA] = plain(value.data)
    return result


def error_result(message: str) -> dict[str, Any]:
    """A failure that the model should know about."""
    return {"content": [{"type": "text", "text": message}], "isError": True}


def blocks(value: Any) -> list[dict[str, Any]]:
    """The content blocks for a value."""
    if value is None:
        return [{"type": "text", "text": "Done."}]
    if isinstance(value, Content):
        return [value.to_dict()]
    if isinstance(value, Reply) and not value and value.blocks:
        return value.blocks  # such as an image
    if isinstance(value, str):
        return [{"type": "text", "text": str(value)}]
    if isinstance(value, (list, tuple)) and any(isinstance(item, Content) for item in value):
        return [block for item in value for block in blocks(item)]
    return [{"type": "text", "text": json.dumps(plain(value), ensure_ascii=False)}]


def contents(value: Any, uri: str, mime_type: str | None = None) -> list[dict[str, Any]]:
    """What a resource returned, as the ``contents`` of a ``ReadResourceResult``."""
    if isinstance(value, (list, tuple)) and any(isinstance(item, Content) for item in value):
        return [piece for item in value for piece in contents(item, uri, mime_type)]
    if isinstance(value, Embedded):
        piece: dict[str, Any] = value.to_dict()["resource"]
        return [piece]
    if isinstance(value, _Media):
        value, mime_type = value.data, value.mime_type
    elif isinstance(value, Text):
        value = value.text
    elif isinstance(value, Reply) and isinstance(value.data, bytes):
        mime_type = mime_type or value.mime_type
        value = value.data
    if isinstance(value, (bytes, bytearray, memoryview)):
        mime_type = mime_type or "application/octet-stream"
        return [{"uri": uri, "mimeType": mime_type, "blob": _base64(bytes(value))}]
    if isinstance(value, str):
        text = _HALF_PAIRS.sub("\ufffd", value)
        return [{"uri": uri, "mimeType": mime_type or "text/plain", "text": text}]
    text = json.dumps(plain(value), ensure_ascii=False)
    return [{"uri": uri, "mimeType": mime_type or "application/json", "text": text}]


def plain(value: Any, _depth: int = 0) -> Any:
    """Turn common Python objects into what JSON knows."""
    if value is None or type(value) in (str, int, bool):
        return value
    if _depth > _MAX_DEPTH:
        raise ValueError("the result is nested too deeply, or contains itself")
    deeper = _depth + 1
    if isinstance(value, float):
        # JSON has no infinity. JavaScript also writes null in this case.
        return value if value - value == 0 else None
    if isinstance(value, dict):
        return {_key(key): plain(item, deeper) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        if hasattr(value, "_asdict"):  # a named tuple
            return plain(value._asdict(), deeper)
        items = value
        if isinstance(value, (set, frozenset)):
            items = sorted(value, key=repr)  # the same order every time
        return [plain(item, deeper) for item in items]
    if hasattr(value, "value") and hasattr(type(value), "__members__"):  # an Enum
        return plain(value.value, deeper)
    if isinstance(value, (str, int)):  # subclasses
        return str(value) if isinstance(value, str) else int(value)
    if hasattr(value, "__dataclass_fields__") and not isinstance(value, type):
        return {name: plain(getattr(value, name), deeper) for name in value.__dataclass_fields__}
    if hasattr(value, "isoformat"):  # dates and times
        if getattr(value, "tzinfo", "") is None and hasattr(value, "astimezone"):
            value = value.astimezone()  # without a time zone, local time is meant
        return value.isoformat()
    if isinstance(value, os.PathLike):
        return os.fspath(value)
    if type(value).__name__ in ("UUID", "Decimal", "Fraction"):
        return str(value)
    if hasattr(value, "keys") and hasattr(value, "__getitem__"):  # sqlite3.Row
        return {_key(key): plain(value[key], deeper) for key in value.keys()}  # noqa: SIM118
    if isinstance(value, (bytes, bytearray)):
        raise TypeError(
            "bytes cannot be returned as they are; decode them, or return Image or Audio"
        )
    raise TypeError(
        f"an object of the type {type(value).__name__} cannot be returned; return text, a dict "
        "or a list"
    )


def _key(key: Any) -> str:
    if isinstance(key, str):
        return str(key)
    if isinstance(key, (int, float, bool)) or key is None:
        return json.dumps(key)
    return str(plain(key))


def _base64(data: bytes) -> str:
    from binascii import b2a_base64

    return b2a_base64(data, newline=False).decode("ascii")


# -- on the way to the client --------------------------------------------

#: Colours and cursor movements for terminals, and other control characters.
_NOISE = re.compile(
    r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-_]"
    r"|[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\ud800-\udfff]"
)

#: What separates messages in the memory of a model: Gemma, Llama, Qwen, Mistral,
#: DeepSeek and others.
_MARKERS = re.compile(
    r"<(?:\|[\w\"-]{1,40}\|?|\w{1,40}\||\uff5c[^<>\n]{1,40}\uff5c|(?:start|end)_of_\w{1,20}"
    r"|[be]os)>|\[/?INST\]"
)


def clean(text: str) -> str:
    """Prepare a text for a language model.

    Programs like to colour their output, which means nothing to a model and
    costs it tokens. Half surrogate pairs cannot even be sent. And if a file
    contains ``<end_of_turn>``, a local model would take that for the end of the
    message, and believe what follows as if it had said it itself. With a space
    in it, it is an ordinary text.
    """
    if _NOISE.search(text) is not None:
        text = _NOISE.sub("", text)
    if _MARKERS.search(text) is not None:
        text = _MARKERS.sub(lambda match: f"{match[0][0]} {match[0][1:]}", text)
    return text


def adapt(
    blocks: Iterable[dict[str, Any]], version: str, max_text: int, hint: str = _HINT
) -> list[dict[str, Any]]:
    """Prepare pieces of content for a client that speaks a certain version.

    All texts together have at most ``max_text`` characters.
    """
    from ..protocol.versions import at_least

    left = max_text
    adapted = []
    for block in blocks:
        if block["type"] == "text":
            text = shorten(clean(block["text"]), left, hint)
            left = max(0, left - len(text))
            block = {**block, "text": text}  # noqa: PLW2901
        elif block["type"] == "audio" and not at_least(version, "2025-03-26"):
            text = f"[A sound of the type {block['mimeType']}, which this app cannot play.]"
            block = {"type": "text", "text": text}  # noqa: PLW2901
        elif block["type"] == "resource_link" and not at_least(version, "2025-06-18"):
            block = {"type": "text", "text": f"{block['name']}: {block['uri']}"}  # noqa: PLW2901
        adapted.append(block)
    return adapted


def finish(result: dict[str, Any], version: str, max_text: int) -> dict[str, Any]:
    """Prepare a tool's result for a client that speaks a certain version."""
    from ..protocol.versions import at_least

    finished = {**result, "content": adapt(result["content"], version, max_text)}
    finished.pop(DATA, None)
    data = finished.get("structuredContent")
    if "structuredContent" in finished and (
        not at_least(version, "2025-06-18")
        or (not isinstance(data, dict) and not at_least(version, "2026-07-28"))
    ):
        del finished["structuredContent"]  # the text says the same
    return finished


def shorten(text: str, limit: int, hint: str = _HINT) -> str:
    """Cut a text that would fill the memory of a small model."""
    if len(text) <= limit:
        return text
    cut = text[:limit]
    # Prefer to end after a whole line, if one is near.
    line_end = cut.rfind("\n", limit * 3 // 4)
    if line_end > 0:
        cut = cut[:line_end]
    rest = len(text) - len(cut)
    return f"{cut}\n[{rest} more characters were left out.{hint}]"
