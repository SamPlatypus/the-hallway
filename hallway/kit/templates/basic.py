"""One simple tool.

Try it:  hallway call my_tool text="one two three"
"""

from typing import Annotated, Literal

from hallway import Field, tool

# A tool is a function. The model learns from its name, the type hints and the
# descriptions how to use it, so keep all of them short and clear.


@tool(read_only=True)
def my_tool(
    text: Annotated[str, Field("The text to look at")],
    unit: Annotated[Literal["words", "letters", "lines"], Field("What to count")] = "words",
) -> int:
    """Counts the words, letters or lines of a text."""
    if unit == "words":
        return len(text.split())
    if unit == "lines":
        return len(text.splitlines())
    return sum(letter.isalpha() for letter in text)
