import os
import unittest

from hallway import ToolError
from hallway.testing import FakeContext, handle, load, run

plugin = load(os.path.join(os.path.dirname(__file__), "..", "my_tool.py"))


class MyToolTest(unittest.TestCase):
    def setUp(self):
        self.ctx = FakeContext()  # with a temporary data_dir

    def test_remembers_visits(self):
        self.assertIn("Nobody", run(plugin.my_tool, ctx=self.ctx).text)
        handle(plugin.remember, "my_tool.visit", ctx=self.ctx, name="Ada", hat="red")
        self.assertIn(": Ada", run(plugin.my_tool, ctx=self.ctx).text)

    def test_needs_a_name(self):
        with self.assertRaises(ToolError):
            handle(plugin.remember, "my_tool.visit", ctx=self.ctx)


if __name__ == "__main__":
    unittest.main()
