import os
import sys

if not __package__:
    # Started as "python3 path/to/hallway". Python then looks for modules in this
    # folder first, where some have the names of other modules.
    folder = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    del sys.path[0]
    if folder not in sys.path:
        sys.path.insert(0, folder)

from hallway.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
