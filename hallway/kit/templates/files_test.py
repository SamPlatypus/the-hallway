import os
import tempfile
import unittest

from hallway.testing import load, run

plugin = load(os.path.join(os.path.dirname(__file__), "..", "my_tool.py"))


class MyToolTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        plugin.FOLDER = os.path.join(folder.name, "notes")

    def test_writes_and_reads(self):
        self.assertEqual(run(plugin.my_tool_list).data, [])
        run(plugin.my_tool_write, name="a.txt", text="milk")
        run(plugin.my_tool_write, name="a.txt", text="bread")
        self.assertEqual(run(plugin.my_tool_list).data, ["a.txt"])
        self.assertEqual(run(plugin.my_tool_read, name="a.txt").text, "bread")

    def test_helps_with_wrong_names(self):
        run(plugin.my_tool_write, name="a.txt", text="milk")
        self.assertIn("a.txt", run(plugin.my_tool_read, name="b.txt").text)
        self.assertTrue(run(plugin.my_tool_read, name="../secret").is_error)


if __name__ == "__main__":
    unittest.main()
