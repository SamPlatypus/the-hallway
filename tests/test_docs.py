"""The examples in the documentation must at least be valid Python."""

import os
import re
import unittest

from .support import ROOT


class Examples(unittest.TestCase):
    def test_python_blocks_compile(self):
        files = [os.path.join(ROOT, "README.md")]
        docs = os.path.join(ROOT, "docs")
        files += [os.path.join(docs, name) for name in os.listdir(docs) if name.endswith(".md")]
        count = 0
        for path in files:
            with open(path, encoding="utf-8") as file:
                text = file.read()
            for match in re.finditer(r"^```python\n(.*?)^```", text, re.DOTALL | re.MULTILINE):
                line = text[: match.start()].count("\n") + 1
                with self.subTest(file=os.path.basename(path), line=line):
                    compile("\n" * line + match[1], path, "exec")
                count += 1
        self.assertGreater(count, 0)

    def test_links_lead_somewhere(self):
        docs = os.path.join(ROOT, "docs")
        files = [os.path.join(docs, name) for name in os.listdir(docs) if name.endswith(".md")]
        for path in [os.path.join(ROOT, "README.md"), *files]:
            with open(path, encoding="utf-8") as file:
                text = file.read()
            for target in re.findall(r"\]\(([^)#\s]+)", text):
                if "://" not in target:
                    with self.subTest(file=os.path.basename(path), target=target):
                        full = os.path.join(os.path.dirname(path), target)
                        self.assertTrue(os.path.exists(full))


if __name__ == "__main__":
    unittest.main()
