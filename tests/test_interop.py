"""Hallway together with the official Python SDK of the protocol.

Skipped if that is not installed (``pip install mcp``). It needs far more
memory than Hallway, so this is not meant to run on the phone.
"""

from __future__ import annotations

import sys
import unittest

from .conformance.server import build
from .support import ROOT, TOKEN, ServerCase

try:
    import anyio
    import httpx2 as httpx
    from mcp import StdioServerParameters
    from mcp.client import Client
    from mcp.client.streamable_http import streamable_http_client
    from mcp_types import CreateMessageResult, ElicitResult, ListRootsResult, Root, TextContent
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


if __name__ == "__main__":
    unittest.main()
