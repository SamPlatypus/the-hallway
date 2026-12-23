import os
import unittest

from hallway.testing import load, run

plugin = load(os.path.join(os.path.dirname(__file__), "..", "my_tool.py"))


class MyToolTest(unittest.TestCase):
    def test_converts(self):
        # In JSON the parameter is called "from", which Python does not allow.
        result = run(plugin.MyToolConvert, amount=5, to="km", **{"from": "mi"})
        self.assertEqual(result.text, "5 mi = 8.04672 km")

    def test_names_the_units(self):
        result = run(plugin.MyToolConvert, amount=5, to="yd", **{"from": "mi"})
        self.assertTrue(result.is_error)
        self.assertIn("km", result.text)
        self.assertIn("km", run(plugin.MyToolUnits).data)


if __name__ == "__main__":
    unittest.main()
