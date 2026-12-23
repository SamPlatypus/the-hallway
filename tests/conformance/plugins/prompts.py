"""The prompts that the conformance suite expects and that are more than a text."""

from __future__ import annotations

from base64 import b64decode

from hallway import Embedded, Image, prompt

#: An image with one red pixel.
PIXEL = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC"
)


@prompt
def test_prompt_with_embedded_resource(resourceUri: str):
    """Has a resource in it.

    Args:
        resourceUri: The address that the resource is to have
    """
    content = Embedded(resourceUri, "Embedded resource content for testing.")
    return [content, "Please process the embedded resource above."]


@prompt
def test_prompt_with_image():
    """Has an image in it."""
    return [Image(b64decode(PIXEL)), "Please analyze the image above."]


@prompt
def test_input_required_result_prompt(ctx):
    """Asks for something first."""
    question = {
        "method": "elicitation/create",
        "params": {
            "message": "What context should the prompt use?",
            "requestedSchema": {
                "type": "object",
                "properties": {"context": {"type": "string"}},
                "required": ["context"],
            },
        },
    }
    answer = ctx.ask_client({"user_context": question})["user_context"]
    return f"Use this context: {(answer.get('content') or {}).get('context')}"
