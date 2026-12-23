"""The resources that the conformance suite expects, as an ordinary plugin."""

from __future__ import annotations

from base64 import b64decode

from hallway import Context, resource, tool

#: An image with one red pixel.
PIXEL = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC"
)


@resource("test://static-text")
def static_text() -> str:
    """A text that never changes."""
    return "This is the content of the static text resource."


@resource("test://static-binary", mime_type="image/png")
def static_binary() -> bytes:
    """An image that never changes."""
    return b64decode(PIXEL)


@resource("test://watched-resource")
def watched_resource() -> str:
    """Something to subscribe to."""
    return "Nothing has happened so far."


@tool
def test_update_resource(ctx: Context):
    """Tells everybody that the watched resource has changed. Not for the suite."""
    ctx.updated("test://watched-resource")


@resource("test://template/{id}/data")
def template_data(id: str) -> dict[str, object]:
    """Data for every id."""
    return {"id": id, "templateTest": True, "data": f"Data for ID: {id}"}
