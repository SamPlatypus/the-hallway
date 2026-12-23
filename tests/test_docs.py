"""The examples in the documentation must work, or at least be valid Python."""

import os
import re
import subprocess
import tempfile
import unittest

from .support import ROOT, python_command

#: Documents whose examples can be run one after the other in one program.
RUNNABLE = ("02-registry.md", "03-tools.md", "04-resources.md", "05-prompts.md")


class Examples(unittest.TestCase):
    def test_python_blocks_run(self):
        for name in RUNNABLE:
            with open(os.path.join(ROOT, "docs", name), encoding="utf-8") as file:
                blocks = re.findall(r"^```python\n(.*?)^```", file.read(), re.DOTALL | re.MULTILINE)
            with self.subTest(file=name), tempfile.TemporaryDirectory() as home:
                done = subprocess.run(
                    python_command("\n".join(blocks)),
                    env={**os.environ, "HOME": home},
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual((done.returncode, done.stderr), (0, ""))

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
