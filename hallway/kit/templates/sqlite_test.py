import os
import unittest

from hallway.testing import FakeContext, load, run

plugin = load(os.path.join(os.path.dirname(__file__), "..", "my_tool.py"))


class MyToolTest(unittest.TestCase):
    def setUp(self):
        self.ctx = FakeContext()  # with a temporary data_dir

    def test_remembers_and_forgets(self):
        run(plugin.my_tool_add, ctx=self.ctx, text="The key is in the box")
        run(plugin.my_tool_add, ctx=self.ctx, text="100% cotton")
        found = run(plugin.my_tool_find, ctx=self.ctx, word="KEY").data
        self.assertEqual([entry["text"] for entry in found], ["The key is in the box"])
        self.assertEqual(len(run(plugin.my_tool_find, ctx=self.ctx, word="%").data), 1)
        run(plugin.my_tool_forget, ctx=self.ctx, id=1)
        self.assertEqual(len(run(plugin.my_tool_find, ctx=self.ctx).data), 1)

    def test_unknown_number(self):
        self.assertTrue(run(plugin.my_tool_forget, ctx=self.ctx, id=7).is_error)


if __name__ == "__main__":
    unittest.main()
