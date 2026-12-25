"""Talking to a local language model that can use the tools of a server.

::

    from hallway import Hallway, LocalModel
    from hallway.chat import Agent

    app = Hallway.from_home()
    with app, app.client() as client:
        agent = Agent(LocalModel("http://127.0.0.1:8080"), client)
        print(agent.ask("What is on my shopping list?"))
"""

from __future__ import annotations

TYPE_CHECKING = False
if TYPE_CHECKING:
    from .agent import Agent as Agent, Step as Step
    from .form import Call as Call
    from .gguf import ModelFile as ModelFile
    from .kept import Kept as Kept

_EXPORTS = {
    "Agent": "agent",
    "Call": "form",
    "Kept": "kept",
    "ModelFile": "gguf",
    "Step": "agent",
}

__all__ = ["Agent", "Call", "Kept", "ModelFile", "Step"]


def __getattr__(name: str) -> object:
    module = _EXPORTS.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from importlib import import_module

    return getattr(import_module(f"{__name__}.{module}"), name)
