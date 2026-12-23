import os
import tempfile
import unittest

from hallway.testing import FakeContext, load, run

plugin = load(os.path.join(os.path.dirname(__file__), "..", "my_tool.py"))


class MyToolTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        plugin.FOLDER = folder.name
        for name, time in (("old.txt", 0), ("new.txt", None)):
            path = os.path.join(folder.name, name)
            open(path, "w").close()
            if time is not None:
                os.utime(path, (time, time))

    def test_deletes_after_asking(self):
        ctx = FakeContext(answers=[True])
        self.assertEqual(run(plugin.my_tool, ctx=ctx, days=7).text, "Deleted: old.txt.")
        self.assertEqual(ctx.questions, ["Delete old.txt?"])
        self.assertEqual(os.listdir(plugin.FOLDER), ["new.txt"])

    def test_respects_a_no(self):
        run(plugin.my_tool, ctx=FakeContext(answers=[False]))
        self.assertEqual(len(os.listdir(plugin.FOLDER)), 2)


if __name__ == "__main__":
    unittest.main()
