import os
import sys
import unittest

from hallway.testing import load, run

plugin = load(os.path.join(os.path.dirname(__file__), "..", "my_tool.py"))


class MyToolTest(unittest.TestCase):
    def use(self, code):
        """Let another program answer instead of the real one."""
        command, plugin.COMMAND = plugin.COMMAND, [sys.executable, "-c", code]
        self.addCleanup(setattr, plugin, "COMMAND", command)

    def test_reports_the_level(self):
        self.use("""print('{"percentage": 81, "status": "NOT_CHARGING", "health": "GOOD"}')""")
        self.assertEqual(run(plugin.my_tool).text, "81%, not charging")

    def test_reports_a_failure(self):
        self.use("import sys; sys.exit('no battery')")
        result = run(plugin.my_tool)
        self.assertTrue(result.is_error)
        self.assertIn("no battery", result.text)


if __name__ == "__main__":
    unittest.main()
