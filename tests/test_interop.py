"""Hallway together with the official Python SDK of the protocol.

Both ways round: its client uses a Hallway server, and one of its servers is
plugged into Hallway. Skipped if it is not installed (``pip install mcp``). It
needs far more memory than Hallway, so this is not meant to run on the phone.
"""

from __future__ import annotations

import json
import socket
import subprocess
import sys
import unittest
import warnings
from base64 import b64decode

from .conformance.server import build
from .support import ROOT, TOKEN, ServerCase, free_port, wait_until
from .test_07_connectors import ConnectorCase

try:
    import anyio
    import httpx2 as httpx
    from mcp import MCPError, StdioServerParameters
    from mcp.client import Client
    from mcp.client.streamable_http import streamable_http_client
    from mcp_types import (
        CreateMessageResult,
        ElicitResult,
        ListRootsResult,
        PromptReference,
        ResourceTemplateReference,
        Root,
        TextContent,
    )
except ImportError:
    Client = None


@unittest.skipIf(Client is None, "the official SDK is not installed")
class OfficialClient(ServerCase):
    MODES = ("auto", "legacy", "2026-07-28")

    def setUp(self):
        super().setUp()
        self.asked = []
        self.notes = []

    async def elicit(self, context, params):
        self.asked.append(params.message)
        fields = params.requested_schema["properties"]
        values = {"string": "Ada", "boolean": True, "integer": 30, "number": 95.5}
        content = {
            name: field.get("default", (field.get("enum") or [values.get(field["type"], [])])[0])
            for name, field in fields.items()
            if "oneOf" not in field
        }
        return ElicitResult(action="accept", content=content)

    async def sample(self, context, params):
        self.asked.append(params.messages[0].content.text)
        text = TextContent(type="text", text="Paris")
        return CreateMessageResult(role="assistant", content=text, model="test")

    async def list_roots(self, context):
        self.asked.append("roots")
        return ListRootsResult(roots=[Root(uri="file:///sdcard", name="Card")])

    async def log(self, params):
        self.notes.append(params.data)

    async def receive(self, message):
        self.notes.append(message)

    def with_client(self, use):
        """Call ``use`` with a client for each way to connect and each protocol."""

        async def everything():
            app = build()
            http = self.http(app)
            command = [sys.executable, ["-m", "tests.conformance.server"]]
            stdio = StdioServerParameters(command=command[0], args=command[1], cwd=ROOT)
            with app:
                url = f"http://127.0.0.1:{http.port}/mcp"
                headers = {"Authorization": f"Bearer {TOKEN}"}
                for mode in self.MODES:
                    async with httpx.AsyncClient(headers=headers) as session:
                        remote = streamable_http_client(url, http_client=session)
                        for name, target in (("stdio", stdio), ("http", remote)):
                            with self.subTest(transport=name, mode=mode), anyio.fail_after(20):
                                async with Client(
                                    target,
                                    mode=mode,
                                    elicitation_callback=self.elicit,
                                    sampling_callback=self.sample,
                                    list_roots_callback=self.list_roots,
                                    logging_callback=self.log,
                                    message_handler=self.receive,
                                ) as client:
                                    await use(client)

        anyio.run(everything)

    def http(self, app):
        from hallway.transport.http import HttpTransport

        transport = HttpTransport(port=0, token=TOKEN)
        app.server.add_transport(transport)
        return transport

    def test_tools(self):
        async def use(client):
            tools = {tool.name: tool for tool in (await client.list_tools()).tools}
            self.assertIn("test_simple_text", tools)
            self.assertEqual(
                tools["test_sampling"].input_schema["properties"], {"prompt": {"type": "string"}}
            )
            kinds = {
                "test_simple_text": ["text"],
                "test_image_content": ["image"],
                "test_audio_content": ["audio"],
                "test_embedded_resource": ["resource"],
                "test_multiple_content_types": ["text", "image", "resource"],
            }
            for name, expected in kinds.items():
                result = await client.call_tool(name, {})
                self.assertEqual([block.type for block in result.content], expected)
            failed = await client.call_tool("test_error_handling", {})
            self.assertTrue(failed.is_error)
            wrong = await client.call_tool("test_sampling", {})
            self.assertTrue(wrong.is_error)
            self.assertIn("prompt", wrong.content[0].text)

        self.with_client(use)

    def test_progress_and_questions(self):
        async def use(client):
            steps = []

            async def progress(done, total, message):
                steps.append((done, total))

            await client.call_tool("test_tool_with_progress", {}, progress_callback=progress)
            self.assertEqual(steps, [(0, 100), (50, 100), (100, 100)])
            self.asked.clear()
            result = await client.call_tool("test_elicitation", {"message": "Who?"})
            self.assertIn('"username": "Ada"', result.content[0].text)
            result = await client.call_tool("test_sampling", {"prompt": "Capital?"})
            self.assertEqual(result.content[0].text, "LLM response: Paris")
            result = await client.call_tool("test_input_required_result_list_roots", {})
            self.assertIn("file:///sdcard", result.content[0].text)
            result = await client.call_tool("test_input_required_result_multi_round", {})
            self.assertEqual(result.content[0].text, "{'name': 'Ada'} {'color': 'Ada'}")
            result = await client.call_tool("test_input_required_result_multiple_inputs", {})
            self.assertFalse(result.is_error, result)
            self.assertEqual(self.asked[:3], ["Who?", "Capital?", "roots"])

        self.with_client(use)

    def test_resources(self):
        async def use(client):
            listed = {item.uri: item for item in (await client.list_resources()).resources}
            self.assertEqual(listed["test://static-binary"].mime_type, "image/png")
            [template] = (await client.list_resource_templates()).resource_templates
            self.assertEqual(template.uri_template, "test://template/{id}/data")
            [text] = (await client.read_resource("test://static-text")).contents
            self.assertEqual(text.text, "This is the content of the static text resource.")
            [image] = (await client.read_resource("test://static-binary")).contents
            self.assertTrue(b64decode(image.blob).startswith(b"\x89PNG"))
            [data] = (await client.read_resource("test://template/a%20b/data")).contents
            self.assertEqual(data.mime_type, "application/json")
            self.assertEqual(json.loads(data.text)["id"], "a b")
            with self.assertRaises(MCPError) as caught:
                await client.read_resource("test://none")
            self.assertEqual(caught.exception.error.data, {"uri": "test://none"})
            ref = ResourceTemplateReference(type="ref/resource", uri=template.uri_template)
            found = await client.complete(ref, {"name": "id", "value": "1"})
            self.assertEqual(found.completion.values, [])

        self.with_client(use)

    def test_prompts(self):
        async def use(client):
            listed = {prompt.name: prompt for prompt in (await client.list_prompts()).prompts}
            arguments = listed["test_prompt_with_arguments"].arguments
            self.assertEqual(
                [(each.name, each.required) for each in arguments], [("arg1", True), ("arg2", True)]
            )
            result = await client.get_prompt(
                "test_prompt_with_arguments", {"arg1": "x", "arg2": "y"}
            )
            [message] = result.messages
            self.assertEqual(message.role, "user")
            self.assertEqual(message.content.text, "Prompt with arguments: arg1='x', arg2='y'")
            result = await client.get_prompt("test_prompt_with_image")
            self.assertEqual([m.content.type for m in result.messages], ["image", "text"])
            result = await client.get_prompt(
                "test_prompt_with_embedded_resource", {"resourceUri": "test://a"}
            )
            self.assertEqual(str(result.messages[0].content.resource.uri), "test://a")
            result = await client.get_prompt("test_input_required_result_prompt")
            self.assertEqual(result.messages[0].content.text, "Use this context: Ada")
            for name, given in (("lost", {}), ("test_prompt_with_arguments", {"arg1": "x"})):
                with self.assertRaises(MCPError) as caught:
                    await client.get_prompt(name, given)
                self.assertEqual(caught.exception.error.code, -32602)
            ref = PromptReference(type="ref/prompt", name="test_prompt_with_arguments")
            found = await client.complete(ref, {"name": "arg1", "value": "par"})
            self.assertEqual(found.completion.values, ["paris", "park", "party"])

        self.with_client(use)

    def test_changed_resources(self):
        uri = "test://watched-resource"

        async def use(client):
            if client.protocol_version >= "2026":
                async with client.listen(resource_subscriptions=[uri]) as changes:
                    await client.call_tool("test_update_resource", {})
                    async for change in changes:
                        self.assertEqual(change.uri, uri)
                        break
                return
            self.notes.clear()
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                await client.subscribe_resource(uri)
            await client.call_tool("test_update_resource", {})
            while not self.notes:
                await anyio.sleep(0.01)
            self.assertEqual(self.notes[0].params.uri, uri)

        self.with_client(use)


SERVER = """
import asyncio, sys
from pydantic import BaseModel
import mcp_types as types
from mcp.server.mcpserver import Context, Image, MCPServer, UserMessage

app = MCPServer("official", instructions="Use it well.")
state = {"n": 0}

class Point(BaseModel):
    x: int
    y: int

class Answer(BaseModel):
    city: str

@app.tool()
def corner(size: int) -> Point:
    return Point(x=size, y=size)

@app.tool()
async def where(ctx: Context) -> str:
    result = await ctx.elicit("Where do you live?", schema=Answer)
    return f"{result.action}: {result.data.city}"

@app.tool()
async def work(steps: int, ctx: Context) -> str:
    for number in range(steps):
        await ctx.report_progress(number + 1, steps, f"step {number + 1}")
        await asyncio.sleep(0.03)
    return "ready"

@app.tool()
def broken() -> str:
    raise RuntimeError("something is broken")

@app.tool()
def picture() -> Image:
    return Image(data=b"PNG", format="png")

@app.tool()
async def bump(ctx: Context) -> str:
    state["n"] += 1
    await ctx.notify_resource_updated("state://n")
    return str(state["n"])

@app.resource("state://n")
def n() -> str:
    return str(state["n"])

@app.resource("user://{name}/profile")
def profile(name: str) -> dict:
    return {"name": name}

@app.prompt()
def review(code: str) -> list:
    return [UserMessage(f"Review this: {code}")]

@app.completion()
async def complete(ref, argument, context):
    names = [name for name in ("ada", "bob", "alan") if name.startswith(argument.value)]
    return types.Completion(values=names)

if len(sys.argv) > 1:
    app.run("streamable-http", port=int(sys.argv[1]), host="127.0.0.1")
else:
    app.run()
"""


@unittest.skipIf(Client is None, "the official SDK is not installed")
class OfficialServer(ConnectorCase):
    """Plugged into Hallway."""

    def reach(self):
        """All ways to reach it, with both protocols."""
        for protocol in ("auto", "legacy"):
            yield {"command": [sys.executable, "-c", SERVER], "protocol": protocol}
        port = free_port()
        process = subprocess.Popen(
            [sys.executable, "-c", SERVER, str(port)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.addCleanup(process.wait)
        self.addCleanup(process.terminate)
        wait_until(lambda: self.listens(port), timeout=20, what="the server")
        for protocol in ("auto", "legacy"):
            yield {"url": f"http://127.0.0.1:{port}/mcp", "protocol": protocol}

    def test_everything(self):
        for settings in self.reach():
            how = "url" if "url" in settings else "stdio", settings["protocol"]
            with self.subTest(how):
                app = self.app(start=False)
                app.connectors.plug("sdk", settings)
                app.start()
                wait_until(lambda: "tools" in app.connectors.status()["sdk"]["offers"], timeout=20)
                self.use(app, settings["protocol"] == "legacy")
                app.stop()

    def listens(self, port):
        with socket.socket() as probe:
            return probe.connect_ex(("127.0.0.1", port)) == 0

    def use(self, app, is_legacy):
        client = self.ask(
            app, on_elicit=lambda _: {"action": "accept", "content": {"city": "Rome"}}
        )
        self.assertIn("sdk_corner", self.names(client))
        result = client.call_tool("sdk_corner", {"size": 3})
        self.assertEqual(result["structuredContent"], {"x": 3, "y": 3})
        self.assertEqual(self.text(client, "sdk_picture"), "image")
        self.assertIn("broken", self.complaint(client, "sdk_broken"))
        steps = []
        client.call_tool("sdk_work", {"steps": 3}, on_progress=lambda *step: steps.append(step))
        self.assertEqual([step[0] for step in steps], [1, 2, 3])
        if is_legacy:
            self.assertEqual(self.text(client, "sdk_where"), "accept: Rome")
        else:  # its own rule: such a question needs the older protocol
            self.assertIn("elicitation/create", self.complaint(client, "sdk_where"))
        [content] = client.read_resource("user://ada/profile")
        self.assertEqual(json.loads(content["text"]), {"name": "ada"})
        found = client.get_prompt("sdk_review", {"code": "x = 1"})
        self.assertEqual(found["messages"][0]["content"]["text"], "Review this: x = 1")
        ref = {"type": "ref/resource", "uri": "user://{name}/profile"}
        self.assertEqual(client.complete(ref, "name", "a"), ["ada", "alan"])
        if not is_legacy:
            with client.listen(uris=["state://n"]) as changes:
                for _ in range(2):  # the first one says that the server has been asked, too
                    self.assertEqual(changes.get(timeout=5)[1]["uri"], "state://n")
                    self.text(client, "sdk_bump")


if __name__ == "__main__":
    unittest.main()
