"""Tools as classes, which can share code and keep something in memory.

Try it:  hallway call my_tool_convert amount=5 from=mi to=km
"""

from typing import Annotated

from hallway import Field, Tool, ToolError


class _UnitTool(Tool):
    """What both tools need."""

    read_only = True
    open_world = False

    def __init__(self) -> None:
        super().__init__()
        # Runs once per process. A good place to load a large file, because the
        # process stays for a while and serves more than one call.
        self.meters = {"m": 1.0, "km": 1000.0, "cm": 0.01, "mi": 1609.344, "ft": 0.3048}

    def size(self, unit: str) -> float:
        if unit not in self.meters:
            raise ToolError(f"{unit!r} is unknown. Known units: {', '.join(self.meters)}.")
        return self.meters[unit]


class MyToolConvert(_UnitTool):
    """Converts a length from one unit to another."""

    def run(
        self,
        amount: Annotated[float, "The length, such as 5"],
        from_: Annotated[str, Field("The unit it is in, such as mi")],
        to: Annotated[str, Field("The unit wanted, such as km")],
    ) -> str:
        converted = amount * self.size(from_) / self.size(to)
        return f"{amount:g} {from_} = {converted:.6g} {to}"


class MyToolUnits(_UnitTool):
    """Lists the units that can be converted."""

    def run(self) -> list[str]:
        return list(self.meters)
