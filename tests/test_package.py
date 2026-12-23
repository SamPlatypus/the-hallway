"""What is installed must be complete."""

import fnmatch
import os
import sys
import unittest

from .support import ROOT


class Package(unittest.TestCase):
    @unittest.skipIf(sys.version_info < (3, 11), "this Python cannot read TOML")
    def test_other_files_are_named(self):
        """Only Python files are taken along by themselves."""
        import tomllib

        with open(os.path.join(ROOT, "pyproject.toml"), "rb") as file:
            named = tomllib.load(file)["tool"]["setuptools"]["package-data"]
        others = []
        for folder, folders, names in os.walk(os.path.join(ROOT, "hallway")):
            folders[:] = [name for name in folders if name != "__pycache__"]
            package = os.path.relpath(folder, ROOT).replace(os.sep, ".")
            for name in names:
                if not name.endswith(".py"):
                    others.append(name)
                    with self.subTest(name, package=package):
                        patterns = named.get(package, [])
                        self.assertTrue(any(fnmatch.fnmatch(name, each) for each in patterns))
        self.assertIn("prompt.md", others)


if __name__ == "__main__":
    unittest.main()
