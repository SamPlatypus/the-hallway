"""Files in a question: *What is missing in @notes/todo.md?*

The model gets the text of the file together with the question. That is faster
than a tool, and works with every model.
"""

from __future__ import annotations

import os
import re

from ..errors import HallwayError, RpcError, ToolError
from ..kit.content import clean, shorten
from ..kit.reply import as_block, text_of

TYPE_CHECKING = False
if TYPE_CHECKING:
    from typing import Any

    from ..client import Client

#: ``@name``, or ``@"a name"``. An address such as ada@example.com is none.
_MENTION = re.compile(r'(?<!\S)@(?:"([^"\n]+)"|(\S+))')
_AFTER = ".,;:!?)"
_MAX_IMAGE_BYTES = 20 * 1024 * 1024


def attach(question: str, client: Client, *, room: int, images: bool = False) -> Any:
    """The content of a message with a question and the files that it mentions.

    A name is that of a resource, such as ``notes/todo.md``, its address, or the
    path of a file. ``room`` is how many characters of each file are used, and
    ``images`` says whether the model can see. Raises
    :class:`~hallway.errors.ToolError` if something does not exist.
    """
    found: list[tuple[str, list[dict[str, Any]]]] = []

    def fill(match: re.Match[str]) -> str:
        name = match[1] or match[2]
        after = ""
        blocks = _read(name, client)
        if blocks is None and not match[1]:
            name, after = name.rstrip(_AFTER), name[len(name.rstrip(_AFTER)) :]
            blocks = _read(name, client)
        if blocks is None:
            raise ToolError(f"There is no file {name}")
        found.append((name, blocks))
        return name + after

    text = _MENTION.sub(fill, question)
    if not found:
        return question
    pictures: list[dict[str, Any]] = []
    for name, blocks in found:
        for block in blocks:
            if block["type"] != "image":
                continue
            if not images:
                raise ToolError(
                    f"The model cannot see {name}. Some can, if they are started with: "
                    "hallway llama --pictures"
                )
            url = f"data:{block['mimeType']};base64,{block['data']}"
            pictures.append({"type": "text", "text": f"{name}:"})
            pictures.append({"type": "image_url", "image_url": {"url": url}})
        words = text_of(blocks)
        if words:
            text += f"\n\n{name}:\n```\n{shorten(clean(words), room, '').strip()}\n```"
        elif not any(block["type"] == "image" for block in blocks):
            raise ToolError(f"{name} contains no text")
    # Pictures come first. Then the model knows them already, if the next conversation
    # begins with the same ones.
    return [*pictures, {"type": "text", "text": text}] if pictures else text


def names(client: Client) -> list[str]:
    """What can be mentioned."""
    try:
        listed = client.list_resources()
    except HallwayError:
        return []
    return sorted(each["name"] for each in listed if each.get("mimeType") != "inode/directory")


def _read(name: str, client: Client) -> list[dict[str, Any]] | None:
    """The content of something. None if it does not exist."""
    if not name:
        return None
    uri = name if "://" in name else _uri_of(name, client)
    if uri is not None:
        try:
            return [as_block(item) for item in client.read_resource(uri)]
        except RpcError as exc:
            raise ToolError(f"{name} cannot be read: {exc.message}") from None
    from ..device.paths import expand_path

    try:
        path = expand_path(name)
    except HallwayError:
        return None
    return _read_file(path) if os.path.isfile(path) else None


def _uri_of(name: str, client: Client) -> str | None:
    try:
        listed = client.list_resources()
    except HallwayError:
        return None
    uris: dict[str, str] = {each["name"]: each["uri"] for each in listed}
    if name in uris:
        return uris[name]
    same = [uri for known, uri in uris.items() if known.casefold() == name.casefold()]
    return same[0] if len(same) == 1 else None


def _read_file(path: str) -> list[dict[str, Any]]:
    """The user may use any file, not only those that are shared with models."""
    from base64 import b64encode

    from ..kit.mime import by_name

    kind = by_name(path) or ""
    try:
        with open(path, "rb") as file:
            data = file.read(_MAX_IMAGE_BYTES + 1)
    except OSError as exc:
        raise ToolError(f"{path} cannot be read: {exc.strerror}") from None
    if kind.startswith("image/"):
        if len(data) > _MAX_IMAGE_BYTES:
            raise ToolError(f"{path} is too large")
        return [{"type": "image", "data": b64encode(data).decode("ascii"), "mimeType": kind}]
    if b"\0" in data[:4096]:
        return []
    return [{"type": "text", "text": data.decode("utf-8", "replace")}]
