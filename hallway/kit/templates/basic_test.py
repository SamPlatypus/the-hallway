import os
import unittest

from hallway.testing import load, run

plugin = load(os.path.join(os.path.dirname(__file__), "..", "my_tool.py"))


class MyToolTest(unittest.TestCase):
    def test_counts(self):
        text = "one two\nthree"
        self.assertEqual(run(plugin.my_tool, text=text).data, 3)
        self.assertEqual(run(plugin.my_tool, text=text, unit="letters").data, 11)
        self.assertEqual(run(plugin.my_tool, text=text, unit="lines").data, 2)

    def test_reports_a_wrong_unit(self):
        result = run(plugin.my_tool, text="one", unit="pages")
        self.assertTrue(result.is_error)
        self.assertIn("unit", result.text)


if __name__ == "__main__":
    unittest.main()
