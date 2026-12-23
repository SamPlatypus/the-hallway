import json
import os
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

from hallway.testing import load, run

plugin = load(os.path.join(os.path.dirname(__file__), "..", "my_tool.py"))


requests = []


class FakeLamp(BaseHTTPRequestHandler):
    def do_PUT(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        requests.append((self.path, body))
        self.send_response(500 if self.path.endswith("hall") else 200)
        self.end_headers()

    def log_message(self, *_):
        pass


class MyToolTest(unittest.TestCase):
    def setUp(self):
        server = HTTPServer(("127.0.0.1", 0), FakeLamp)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
        address, plugin.ADDRESS = plugin.ADDRESS, f"http://127.0.0.1:{server.server_port}"
        self.addCleanup(setattr, plugin, "ADDRESS", address)

    def test_turns_it_on(self):
        result = run(plugin.my_tool, room="kitchen", on=True)
        self.assertEqual(result.text, "The light in the kitchen is on.")
        self.assertEqual(requests[-1], ("/lamps/kitchen", {"on": True}))

    def test_reports_problems(self):
        self.assertIn("500", run(plugin.my_tool, room="hall", on=False).text)
        plugin.ADDRESS = "http://127.0.0.1:9"
        self.assertIn("cannot be reached", run(plugin.my_tool, room="hall", on=False).text)


if __name__ == "__main__":
    unittest.main()
