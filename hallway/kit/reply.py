"""What ``ctx.read``, ``ctx.call`` and ``ctx.fill`` return: a text, and the data behind it."""

from __future__ import annotations

import json

TYPE_CHECKING = False
if TYPE_CHECKING:
    from typing import Any


#: Where the result of a tool keeps the data that is only for programs. Clients never see it.
DATA = "_data"
_TABLES = ("text/csv", "text/tab-separated-values")


class Reply(str):
    """A text that knows the data behind it.

    It is the text that a language model would read, and can be used like any
    other. ``data`` is the same for programs, such as a dict or a list, or the
    bytes of a file that is no text. ``blocks`` are the pieces it consists of, in
    the form of the protocol: texts, images and so on. ``mime_type`` is known if
    it was a resource. If it was a prompt, ``messages`` also says who speaks.

    A tool can return one, too. Models then get the text, while prompts and other
    tools can also use the data::

        return Reply("Ada, Grace", data=[{"name": "Ada"}, {"name": "Grace"}])
    """

    messages: list[dict[str, Any]] | None = None
    blocks: list[dict[str, Any]]
    mime_type: str
    _data: Any
    _is_known: bool

    def __new__(
        cls,
        text: str,
        *,
        data: Any = None,
        blocks: list[dict[str, Any]] | None = None,
        mime_type: str = "",
    ) -> Reply:
        reply = super().__new__(cls, text)
        reply.blocks = [{"type": "text", "text": text}] if blocks is None else blocks
        reply.mime_type = mime_type
        reply._data = data
        reply._is_known = data is not None
        return reply

    @property
    def data(self) -> Any:
        if not self._is_known:
            self._is_known = True
            try:
                if self.mime_type in _TABLES:
                    from .table import from_csv

                    self._data = from_csv(self)
                # Many tools and web services write JSON without saying so.
                elif self.lstrip()[:1] in ("{", "["):
                    self._data = json.loads(self)
            except ValueError:
                pass  # it only looks like that
        return self._data


def from_tool(result: dict[str, Any]) -> Reply:
    """For a ``CallToolResult``."""
    blocks = result["content"]
    data = result.get("structuredContent", result.get(DATA))
    return Reply(text_of(blocks), data=data, blocks=blocks)


def from_resource(result: dict[str, Any]) -> Reply:
    """For a ``ReadResourceResult``."""
    contents = result["contents"]
    text = "\n".join(item["text"] for item in contents if "text" in item)
    data = None
    mime_type = contents[0].get("mimeType", "") if len(contents) == 1 else ""
    if len(contents) == 1 and "blob" in contents[0]:
        from binascii import a2b_base64

        data = a2b_base64(contents[0]["blob"])
    blocks = [as_block(item) for item in contents]
    return Reply(text, data=data, blocks=blocks, mime_type=mime_type)


def from_prompt(result: dict[str, Any]) -> Reply:
    """For a ``GetPromptResult``."""
    blocks = [message["content"] for message in result["messages"]]
    reply = Reply(text_of(blocks, "\n\n"), blocks=blocks)
    reply.messages = result["messages"]
    return reply


def text_of(blocks: list[dict[str, Any]], between: str = "\n") -> str:
    """All text in some pieces of content."""
    texts = []
    for block in blocks:
        if block["type"] == "text":
            texts.append(block["text"])
        elif block["type"] == "resource" and "text" in block["resource"]:
            texts.append(block["resource"]["text"])
        elif block["type"] == "resource_link":
            texts.append(f"{block['name']}: {block['uri']}")
    return between.join(texts)


def as_block(item: dict[str, Any]) -> dict[str, Any]:
    """The content of a resource as a piece of a message."""
    kind = item.get("mimeType", "").partition("/")[0]
    if "blob" in item and kind in ("image", "audio"):
        return {"type": kind, "data": item["blob"], "mimeType": item["mimeType"]}
    return {"type": "resource", "resource": item}
