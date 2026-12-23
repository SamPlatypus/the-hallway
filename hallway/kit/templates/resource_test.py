"""Run with: python -m unittest discover ~/.hallway/plugins/tests"""

import os
import unittest
from datetime import date

from hallway import NotFound
from hallway.testing import FakeContext, load, read, run

plugin = load(os.path.join(os.path.dirname(__file__), "..", "my_tool.py"))


class MyToolTest(unittest.TestCase):
    def test_what_was_added_can_be_read(self):
        ctx = FakeContext()
        run(plugin.add_to_my_tool, text="first", ctx=ctx)
        run(plugin.add_to_my_tool, text="second", ctx=ctx)
        found = read(plugin.my_tool, f"my-tool://{date.today()}", ctx=ctx)
        self.assertEqual(found.text, "first\nsecond\n")
        self.assertEqual(plugin.days(ctx), [str(date.today())])

    def test_there_is_nothing_for_other_days(self):
        with self.assertRaises(NotFound):
            read(plugin.my_tool, "my-tool://1999-12-31", ctx=FakeContext())


if __name__ == "__main__":
    unittest.main()
