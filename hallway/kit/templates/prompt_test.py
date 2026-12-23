import os
import unittest

from hallway.testing import fill, load

prompt = load(os.path.join(os.path.dirname(__file__), "..", "my_tool.md"))


class MyToolTest(unittest.TestCase):
    def test_quotes_the_text(self):
        self.assertIn("> one\n> two", fill(prompt, text="one\ntwo").text)

    def test_is_for_beginners_unless_somebody_else_is_named(self):
        self.assertIn("to a beginner", fill(prompt, text="x").text)
        self.assertIn("to a child", fill(prompt, text="x", reader="a child").text)


if __name__ == "__main__":
    unittest.main()
