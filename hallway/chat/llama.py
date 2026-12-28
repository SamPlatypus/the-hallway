"""Starts llama-server so that it suits a phone, and so that the model knows the tools.

Without options it is made for a computer: it would divide its room among four
conversations, use all cores although the fast ones then wait for the slow ones,
and keep up to 8 GB of old conversations in memory. Worse, the template inside of
Gemma 3 does not know that there are tools, and llama-server drops them without
a word.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys

from ..device import facts, termux
from ..device.cores import fast_cores
from ..errors import HallwayError
from .agent import INTRODUCTION

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Collection, Sequence
    from typing import Any

    from ..home import Home
    from .gguf import ModelFile

PROGRAM = "llama-server"
#: For how many tokens there is room. The tools of a usual server need a quarter of it.
CONTEXT = 8192
#: What is still enough, if the phone has little memory.
MIN_CONTEXT = 4096
#: How much of the memory of a phone a model may need. The rest is for Android.
MEMORY_SHARE = 0.75
#: What llama-server needs besides the model and the conversation.
_MORE_BYTES = 210_000_000
#: What it needs for a token if the file of the model does not say. That is much.
_TOKEN_BYTES = 140_000
#: States to which the model can go back without reading everything again. One is the
#: end of the tools, and the last answer needs up to three. This only matters if
#: ``--swa-full`` is not used, or if a model cannot go back in another way.
CHECKPOINTS = 4
#: Room for conversations that others have interrupted, in MB. A model with 4 billion
#: parameters needs more than 500 for each of them, which is a lot on a phone. Instead,
#: ``hallway chat`` lets it remember the tools from a file. See :mod:`hallway.chat.kept`.
CACHE_MB = 0
#: After so many seconds without a question, the model leaves the memory, and the next
#: question brings it back. Some gigabytes that nobody uses are the first thing that
#: Android looks for when another app needs memory, and then it ends the whole program.
SLEEP_SECONDS = 600
#: How many tokens a picture may have. Gemma 4 takes up to 1120, for which it needs seven
#: times as long as for 280, and it can read nearly everything with these as well. Other
#: models have a number of their own, such as 256 of Gemma 3.
PICTURE_TOKENS = 280
#: How long a tool may take. The server of the tools ends them sooner.
_TOOL_MS = 600_000
#: How the tools are called on the page. Without that, Gemma 4 often takes a tool of the page
#: itself, which searches old conversations. Gemma 3 would write the name instead of a call,
#: so its template says something else at this place.
_USE_THESE = "Use the tool hallway_search_files or hallway_list_files for them at once."
#: What the model hears first on the page of llama-server, which otherwise gives it nothing
#: but the tools. Then small models ask the user for details instead of looking. The words
#: were chosen by trying. Browsers keep the text, so nothing in here may get out of date, and
#: it has to suit every model.
_FOR_THE_PAGE = f"""\
{{}} The notes, lists and plans of the user are in files.
The answers to questions such as "When is my flight?", "Do I need new shoes?" or "What is left to \
do?" are in these files. {_USE_THESE} \
Never ask for more information, and never say that you have no access.
Only small talk, jokes, general knowledge such as history or cooking, translations and texts such \
as a poem need no tool. Answer them directly."""
_TEMPLATE = "gemma3.jinja"


def find_program() -> str:
    path = termux.program(PROGRAM)
    if path is None:
        raise HallwayError(
            f"{PROGRAM} is missing. In Termux, install it with: pkg install llama-cpp"
        )
    return path


def known_options(program: str) -> set[str]:
    """The options that this version has. New ones appear every few weeks."""
    try:
        text = subprocess.run(
            [program, "--help"],
            check=False,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=30,
        ).stdout
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise HallwayError(f"{program} does not run: {exc}") from exc
    return set(re.findall(r"(?<![\w-])--[a-z][a-z0-9-]*", text))


def command(
    program: str,
    model: ModelFile,
    home: Home,
    *,
    port: int,
    context: int = 0,
    tools: bool = True,
    thinks: bool = False,
    system: str = INTRODUCTION,
    known: Collection[str],
    more: Sequence[str] = (),
) -> list[str]:
    """How to start llama-server.

    ``system`` says who the model is on the page of llama-server. ``more`` are
    options of the user, which win.
    """
    room = context or room_for(model)
    options: dict[str, Any] = {
        "--model": model.path,
        "--port": port,
        "--ctx-size": room,
        "--parallel": 1,
        "--ctx-checkpoints": CHECKPOINTS,
        "--cache-ram": CACHE_MB,
        "--sleep-idle-seconds": SLEEP_SECONDS,
        "--slot-save-path": home.llama,
    }
    if room <= CONTEXT:
        # Gemma 3 looks at the last 1024 tokens in most of its layers, and llama-server
        # forgets the others there. Then every new conversation reads all the tools
        # again. Up to this room, remembering them needs no more than the checkpoints.
        options["--swa-full"] = None
    if is_too_large(model, room):
        # Usually the weights are copied into the order that suits the processor. Such a
        # copy has to stay in memory. What is only in the file, Android can read again,
        # and then it need not end the program. It is slower, though.
        options["--no-repack"] = None
    cores = fast_cores()
    if cores:
        options["--threads"] = len(cores)
    if model.leaves_tools_out:
        options["--chat-template-file"] = template()
    if model.eyes:
        options["--mmproj"] = model.eyes
    if model.eyes or "--mmproj" in more:
        options["--image-max-tokens"] = PICTURE_TOKENS
    if not thinks:
        options["--reasoning"] = "off"  # its page in the browser can still ask for it
    if tools:
        options["--mcp-servers-config"] = _servers(home)
        # Every app on the phone can reach the port, and so the tools.
        options["--api-key-file"] = home.model_key
        # It would stand above every conversation, and a phone has little room.
        page = {"systemMessage": _FOR_THE_PAGE.format(system), "showSystemMessage": False}
        options["--ui-config"] = json.dumps(page, ensure_ascii=False)
    found = [program]
    for name, value in options.items():
        if name in known and name not in more:
            found += [name] if value is None else [name, str(value)]
    return [*found, *more]


def memory_for(model: ModelFile, room: int) -> int:
    """How many bytes the model needs all the time, with room for so many tokens."""
    weights = model.size - model.table_bytes
    # While it looks at a picture, it needs about half as much again as the file has.
    seeing = os.path.getsize(model.eyes) * 3 // 2 if model.eyes else 0
    return weights + (model.token_bytes or _TOKEN_BYTES) * room + _MORE_BYTES + seeing


def is_too_large(model: ModelFile, room: int) -> bool:
    """Whether the model needs more memory than this phone can spare."""
    total = facts.memory().get("total", 0)
    return bool(total) and memory_for(model, room) > total * MEMORY_SHARE


def room_for(model: ModelFile) -> int:
    """For how many tokens there should be room on this phone."""
    room = min(CONTEXT, model.context or CONTEXT)
    while room // 2 >= MIN_CONTEXT and is_too_large(model, room):
        room //= 2
    return room


def template() -> str:
    """The path of the template for Gemma 3 that knows about tools."""
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), _TEMPLATE)


def _servers(home: Home) -> str:
    """The file that tells llama-server about us. Other servers in it stay."""
    path = os.path.join(home.llama, "mcp.json")
    try:
        with open(path, encoding="utf-8") as file:
            before = json.load(file)
    except (OSError, ValueError):
        before = {}
    others = before.get("mcpServers") if isinstance(before, dict) else None
    package = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    ours = {
        "command": sys.executable,
        "args": [package, "connect", "--home", home.path],
        "timeout_ms": _TOOL_MS,
    }
    wanted = {"mcpServers": {**(others if isinstance(others, dict) else {}), "hallway": ours}}
    if wanted != before:
        with open(path, "w", encoding="utf-8") as file:
            json.dump(wanted, file, indent=2)
            file.write("\n")
    return path
