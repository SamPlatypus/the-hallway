import os
import socket
import unittest

from hallway import ToolError
from hallway.testing import load, plug

plugin = load(os.path.join(os.path.dirname(__file__), "..", "my_tool.py"))


class MyToolTest(unittest.TestCase):
    def test_lamp(self):
        with socket.create_server(("127.0.0.1", 0)) as server:  # plays the lamp
            port = server.getsockname()[1]
            with plug(plugin.MyTool, address=f"127.0.0.1:{port}") as lamp:
                connection, _ = server.accept()
                with connection:
                    self.assertEqual(lamp.run("switch", on=True).text, "It is on.")
                    self.assertEqual(connection.recv(100), b"on\n")
                    connection.sendall(b"left\n")
                    self.assertEqual(lamp.wait_for("pressed").data, {"button": "left"})

    def test_lamp_without_power(self):
        with socket.create_server(("127.0.0.1", 0)) as server:
            port = server.getsockname()[1]
        with self.assertRaisesRegex(ToolError, "refused"):
            plug(plugin.MyTool, address=f"127.0.0.1:{port}").__enter__()


if __name__ == "__main__":
    unittest.main()
