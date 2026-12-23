import os
import unittest

from hallway.testing import FakeContext, fill, load

prompt = load(os.path.join(os.path.dirname(__file__), "..", "my_tool.md"))


class MyToolTest(unittest.TestCase):
    def test_the_first_answer_is_a_part_of_the_second_question(self):
        ctx = FakeContext(samples=["It must be: he and I go."])
        text = fill(prompt, ctx=ctx, text="me and him goes").text
        self.assertIn("> me and him goes", ctx.prompts[0])
        self.assertIn("It must be: he and I go.", text)

    def test_the_reader_does_all_steps_if_there_is_no_model(self):
        self.assertIn("Step 1:", fill(prompt, text="me and him goes").text)


if __name__ == "__main__":
    unittest.main()
