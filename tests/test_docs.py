"""The examples in the documentation must work, or at least be valid Python."""

import json
import os
import re
import subprocess
import tempfile
import unittest

from hallway.config import Config, keys

from .support import ROOT, free_port, python_command

#: Documents whose examples can be run one after the other in one program.
RUNNABLE = (
    "02-registry.md",
    "03-tools.md",
    "04-resources.md",
    "05-prompts.md",
    "06-mobile.md",
    "07-connectors.md",
    "07-events.md",
    "07-integration.md",
)


def documents() -> dict[str, str]:
    """The path and the text of each document."""
    docs = os.path.join(ROOT, "docs")
    names = sorted(name for name in os.listdir(docs) if name.endswith(".md"))
    found = {}
    for path in [os.path.join(ROOT, "README.md"), *(os.path.join(docs, name) for name in names)]:
        with open(path, encoding="utf-8") as file:
            found[path] = file.read()
    return found


def headings(text: str) -> set[str]:
    """What a link to a heading looks like on GitHub: ``the-phone`` for ``### The phone``."""
    text = re.sub(r"^```.*?^```", "", text, flags=re.DOTALL | re.MULTILINE)
    found: set[str] = set()
    for title in re.findall(r"^#+ (.*)$", text, re.MULTILINE):
        name = re.sub(r"[^\w\- ]", "", title.lower()).replace(" ", "-")
        count = sum(1 for other in found if re.fullmatch(rf"{re.escape(name)}(-\d+)?", other))
        found.add(f"{name}-{count}" if count else name)
    return found


class Examples(unittest.TestCase):
    def test_python_blocks_run(self):
        for name in RUNNABLE:
            with open(os.path.join(ROOT, "docs", name), encoding="utf-8") as file:
                blocks = re.findall(r"^```python\n(.*?)^```", file.read(), re.DOTALL | re.MULTILINE)
            # Nothing but mistakes goes to stderr, and no port that others may need is used.
            code = "from hallway import log\nlog.configure('warning')\n" + "\n".join(blocks)
            code = re.sub(r"(?<=\.http\()\d+", lambda _: str(free_port()), code)
            with self.subTest(file=name), tempfile.TemporaryDirectory() as home:
                done = subprocess.run(
                    python_command(code),
                    # On a phone, documents: must not be the real folder.
                    env={**os.environ, "HOME": home, "EXTERNAL_STORAGE": home},
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual((done.returncode, done.stderr), (0, ""))

    def test_python_blocks_compile(self):
        count = 0
        for path, text in documents().items():
            for match in re.finditer(r"^```python\n(.*?)^```", text, re.DOTALL | re.MULTILINE):
                line = text[: match.start()].count("\n") + 1
                with self.subTest(file=os.path.basename(path), line=line):
                    compile("\n" * line + match[1], path, "exec")
                count += 1
        self.assertGreater(count, 0)

    def test_settings(self):
        """All of them are explained somewhere, and the example has no mistake."""
        texts = documents()
        everything = "\n".join(texts.values())
        for key in keys():
            with self.subTest(key):
                self.assertIn(f"`{key}`", everything)
        text = texts[os.path.join(ROOT, "docs", "06-mobile.md")]
        blocks = re.findall(r"^```json\n(.*?)^```", text, re.DOTALL | re.MULTILINE)
        [example] = [json.loads(block) for block in blocks if "folders" in block]
        self.assertEqual(Config(example).unknown, [])

    def test_links_lead_somewhere(self):
        texts = documents()
        for path, text in texts.items():
            for target in re.findall(r"\]\(([^)\s]+)", text):
                if "://" in target:
                    continue
                name, _, heading = target.partition("#")
                with self.subTest(file=os.path.basename(path), target=target):
                    full = os.path.normpath(os.path.join(os.path.dirname(path), name))
                    self.assertTrue(os.path.exists(full if name else path))
                    if heading:
                        self.assertIn(heading, headings(texts[full if name else path]))


if __name__ == "__main__":
    unittest.main()
