"""The tools that the conformance suite expects, as an ordinary plugin."""

from __future__ import annotations

import io
import json
import struct
import time
import wave
import zlib
from typing import Annotated, Any

from hallway import Audio, Embedded, Image, Text, ToolError, tool

ELICIT = "elicitation/create"


def make_image() -> bytes:
    """One red pixel."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        checksum = struct.pack(">I", zlib.crc32(kind + data))
        return struct.pack(">I", len(data)) + kind + data + checksum

    header = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    pixels = zlib.compress(b"\0\xff\0\0")
    parts = chunk(b"IHDR", header) + chunk(b"IDAT", pixels) + chunk(b"IEND", b"")
    return b"\x89PNG\r\n\x1a\n" + parts


def make_sound() -> bytes:
    """A short silence."""
    file = io.BytesIO()
    with wave.open(file, "wb") as sound:
        sound.setnchannels(1)
        sound.setsampwidth(2)
        sound.setframerate(8000)
        sound.writeframes(b"\0\0" * 80)
    return file.getvalue()


# -- kinds of content ----------------------------------------------------


@tool
def test_simple_text():
    """Returns a text."""
    return "This is a simple text response for testing."


@tool
def test_image_content():
    """Returns an image."""
    return Image(make_image())


@tool
def test_audio_content():
    """Returns a sound."""
    return Audio(make_sound())


@tool
def test_embedded_resource():
    """Returns a resource."""
    text = "This is an embedded resource content."
    return Embedded("test://embedded-resource", text, "text/plain")


@tool
def test_multiple_content_types():
    """Returns a text, an image and a resource."""
    data = json.dumps({"test": "data", "value": 123})
    return [
        Text("Multiple content types test:"),
        Image(make_image()),
        Embedded("test://mixed-content-resource", data, "application/json"),
    ]


@tool
def test_error_handling():
    """Always fails."""
    raise ToolError("This tool intentionally returns an error for testing")


# -- messages while working ----------------------------------------------


@tool
def test_tool_with_logging(ctx):
    """Sends three notes."""
    ctx.log("Tool execution started")
    time.sleep(0.05)
    ctx.log("Tool processing data")
    time.sleep(0.05)
    ctx.log("Tool execution completed")
    return "Tool with logging executed successfully"


@tool
def test_logging_tool(ctx):
    """Sends a note, which only clients may get that want it."""
    ctx.log("This is a note")
    return "Logged"


@tool
def test_tool_with_progress(ctx):
    """Reports its progress."""
    for done in (0, 50, 100):
        ctx.progress(done, 100)
        time.sleep(0.05)
    return "Done"


# -- schemas -------------------------------------------------------------


@tool
def test_custom_headers(
    region: Annotated[str, "Where to look", {"x-mcp-header": "Region"}],
):
    """Has a parameter that is repeated in an HTTP header."""
    return region


SCHEMA_2020_12 = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "type": "object",
    "$defs": {
        "address": {
            "$anchor": "addressDef",
            "type": "object",
            "properties": {"street": {"type": "string"}, "city": {"type": "string"}},
        }
    },
    "properties": {
        "name": {"type": "string"},
        "address": {"$ref": "#/$defs/address"},
        "contactMethod": {"type": "string", "enum": ["phone", "email"]},
        "phone": {"type": "string"},
        "email": {"type": "string"},
    },
    "allOf": [{"anyOf": [{"required": ["phone"]}, {"required": ["email"]}]}],
    "if": {"properties": {"contactMethod": {"const": "phone"}}, "required": ["contactMethod"]},
    "then": {"required": ["phone"]},
    "else": {"required": ["email"]},
    "additionalProperties": False,
}


@tool(input_schema=SCHEMA_2020_12)
def json_schema_2020_12_tool(**arguments: Any):
    """Has a schema with the less common words of JSON Schema."""
    return json.dumps(arguments)


# -- questions, with the functions that most tools would use --------------


@tool
def test_missing_capability(ctx):
    """Needs a client with a language model."""
    return ctx.sample("Generate a greeting")


@tool
def test_streaming_elicitation(ctx):
    """Reports progress and asks the user."""
    ctx.progress(1, 2)
    return str(ctx.ask("What is your name?", name=str))


@tool
def test_sampling(ctx, prompt: str):
    """Passes a prompt on to the client's model."""
    return f"LLM response: {ctx.sample(prompt, max_tokens=100)}"


@tool
def test_input_required_result_list_roots(ctx):
    """Asks for the client's directories."""
    return [root["uri"] for root in ctx.roots()]


@tool
def test_input_required_result_request_state(ctx):
    """Asks once and checks what the client sends back."""
    answer = ctx.ask("Please confirm", ok=bool)
    return f"state-ok: {answer}"


@tool
def test_input_required_result_tampered_state(ctx):
    """Asks once; the client is going to change the state."""
    return str(ctx.ask("Please confirm", ok=bool))


@tool
def test_input_required_result_multi_round(ctx):
    """Asks two questions, one after the other."""
    name = ctx.ask("Step 1: What is your name?", name=str)
    color = ctx.ask("Step 2: What is your favorite color?", color=str)
    return f"{name} {color}"


@tool
def test_input_required_result_capabilities(ctx):
    """Asks only for what the client can do."""
    found = []
    if ctx.can_ask:
        found.append(ctx.ask("What is your name?", name=str))
    if ctx.can_sample:
        found.append(ctx.sample("Generate a greeting"))
    return str(found)


# -- questions in the form of the protocol --------------------------------


def form(message: str, properties: dict[str, Any], *required: str) -> dict[str, Any]:
    schema: dict[str, Any] = {"type": "object", "properties": properties}
    if required:
        schema["required"] = list(required)
    return {"method": ELICIT, "params": {"message": message, "requestedSchema": schema}}


def sampling(text: str, max_tokens: int) -> dict[str, Any]:
    message = {"role": "user", "content": {"type": "text", "text": text}}
    params = {"messages": [message], "maxTokens": max_tokens}
    return {"method": "sampling/createMessage", "params": params}


def show(answer: dict[str, Any]) -> str:
    return f"action={answer['action']}, content={json.dumps(answer.get('content'))}"


ASK_NAME = form("What is your name?", {"name": {"type": "string"}}, "name")


@tool
def test_elicitation(ctx, message: str):
    """Shows a form with two fields."""
    text = {"type": "string"}
    fields = {
        "username": {**text, "description": "User's response"},
        "email": {**text, "description": "User's email address"},
    }
    answers = ctx.ask_client({"form": form(message, fields, "username", "email")})
    return f"User response: {show(answers['form'])}"


@tool
def test_elicitation_sep1034_defaults(ctx):
    """Shows a form that is filled in already."""
    status = ["active", "inactive", "pending"]
    fields = {
        "name": {"type": "string", "default": "John Doe"},
        "age": {"type": "integer", "default": 30},
        "score": {"type": "number", "default": 95.5},
        "status": {"type": "string", "enum": status, "default": "active"},
        "verified": {"type": "boolean", "default": True},
    }
    answers = ctx.ask_client({"form": form("Please review", fields)})
    return f"Elicitation completed: {show(answers['form'])}"


@tool
def test_elicitation_sep1330_enums(ctx):
    """Shows a form with every kind of choice."""

    def titled(word: str) -> list[dict[str, str]]:
        names = ("First", "Second", "Third")
        return [{"const": f"value{n}", "title": f"{t} {word}"} for n, t in enumerate(names, 1)]

    plain = ["option1", "option2", "option3"]
    fields = {
        "untitledSingle": {"type": "string", "enum": plain},
        "titledSingle": {"type": "string", "oneOf": titled("Option")},
        "legacyEnum": {
            "type": "string",
            "enum": ["opt1", "opt2", "opt3"],
            "enumNames": ["Option One", "Option Two", "Option Three"],
        },
        "untitledMulti": {"type": "array", "items": {"type": "string", "enum": plain}},
        "titledMulti": {"type": "array", "items": {"anyOf": titled("Choice")}},
    }
    answers = ctx.ask_client({"form": form("Please choose", fields)})
    return f"Elicitation completed: {show(answers['form'])}"


@tool
def test_input_required_result_elicitation(ctx):
    """Asks for a name."""
    answer = ctx.ask_client({"user_name": ASK_NAME})["user_name"]
    return f"Hello, {(answer.get('content') or {}).get('name')}!"


@tool
def test_input_required_result_sampling(ctx):
    """Asks the client's model."""
    request = sampling("What is the capital of France?", 100)
    answer = ctx.ask_client({"capital_question": request})["capital_question"]
    return answer["content"]["text"]


@tool
def test_input_required_result_multiple_inputs(ctx):
    """Asks for three things at once."""
    answers = ctx.ask_client(
        {
            "user_name": ASK_NAME,
            "greeting": sampling("Generate a greeting", 50),
            "client_roots": {"method": "roots/list", "params": {}},
        }
    )
    return json.dumps(answers)
