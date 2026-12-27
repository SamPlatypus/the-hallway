# Stage 3: Tool system

Tools are Python functions that a language model can call. This stage turns functions
into tools, checks what goes in and out, runs plugins in a sandbox, and helps to write
new ones.

## A tool in five minutes

```
$ hallway new word_count --test
$ hallway check word_count
$ hallway call word_count text="one two three"
3
```

(`python -m hallway` does the same inside this repository, without installing anything.)

The first command creates `~/.hallway/plugins/word_count.py`. That is all it takes: a
server that is running already offers the tool from its next request on. Every other file
in that folder works the same way:

```python
from typing import Annotated, Literal

from hallway import ToolError, tool

RATES = {"km": 1.0, "mi": 1.609344}


@tool(read_only=True)
def distance(
    amount: Annotated[float, "How far"],
    unit: Annotated[Literal["km", "mi"], "The unit of the amount"],
) -> str:
    """Converts kilometres to miles and back."""
    if amount < 0:
        raise ToolError("A distance cannot be negative.")
    other = "mi" if unit == "km" else "km"
    return f"{amount * RATES[unit] / RATES[other]:.2f} {other}"
```

The name, the type hints and the docstring are what the model learns about the tool.
`Literal`, `Optional`, lists, `TypedDict`, dataclasses, enums, dates and paths all work as
types. `ToolError` is for problems that the model should read; it can then try again.

The decorator can say more: `read_only`, `destructive`, `idempotent` and `open_world` tell apps
whether they have to ask the user first, `timeout=5` limits the time, and `min_battery=30` keeps
a tool from running down the battery.

`hallway new` without a name lists the templates: `basic`, `files`, `sqlite`, `program`,
`web`, `ask` and `classes`, and those of the later stages.

## How the parts fit together

```mermaid
flowchart LR
    client([client]) -- "tools/call" --> tools[tools/feature.py]
    tools --> checks[checks.py] --> repair[repair.py]
    tools -- "tool of the application" --> inline[kit/inline.py] --> function([your function])
    tools -- "tool of a plugin" --> pool[sandbox/pool.py]
    pool --> process[process.py] <-- "socket pair" --> worker
    subgraph own process
        worker[worker.py] --> guard[guard.py]
        worker --> plugin([plugin file])
    end
```

| Module | Responsibility |
| --- | --- |
| `kit/` | For authors: type hints to schemas (`hints.py`), docstrings, results (`content.py`), `Context`, templates (`scaffold.py`). |
| `tools/tool.py` | The decorator `@tool` and the base class `Tool`. |
| `tools/feature.py` | `Tools`: answers `tools/list` and `tools/call`. |
| `tools/checks.py`, `repair.py` | Validates arguments and results, and repairs arguments. |
| `sandbox/plugins.py` | `PluginFolder`: turns files into plugins. |
| `sandbox/pool.py`, `process.py` | Starts, reuses, limits and ends the processes of plugins. |
| `sandbox/worker.py`, `guard.py`, `limits.py` | Run inside such a process. |
| `sandbox/needs.py` | `NEEDS`: what a plugin declares. |
| `sandbox/inprocess.py` | The fallback for systems without other processes. |
| `app.py` | `Hallway`: a server with everything in place. |
| `cli/` | The `hallway` command. |
| `testing.py` | Calls a tool in a test, without a server. |

### What happens during a call

1. The arguments are checked against the schema. If they do not match, the server looks
   for an interpretation that does, for example `5` for `"5"`.
2. A process for the plugin is started, unless one is waiting. It limits itself, and
   only then loads the plugin.
3. The function runs. Progress, notes and questions travel to the client meanwhile.
4. The result is checked against the output schema, cut if it is too long for a model,
   and brought into the form that the client's protocol version knows.
5. The process waits a minute for the next call and is then ended.

## What a plugin may do

A plugin can calculate and use its own folder, `ctx.data_dir`. Everything else has to be
listed near the top of its file:

```python
NEEDS = {
    "read": ["documents:"],  # or any other path
    "write": ["~/notes"],  # includes reading
    "network": ["192.168.1.20"],  # or True for every address
    "programs": ["termux-battery-status"],  # or True for every program
    "env": ["LAMP_TOKEN"],  # environment variables
    "resources": ["device://battery", "notes/*"],  # of this server, for ctx.read()
    "tools": ["search_files"],  # for ctx.call(), or True for all
    "prompts": ["persona"],  # for ctx.fill()
    "events": ["window.open"],  # for ctx.emit(), besides those that begin with its name
    "memory_mb": 512,
}
```

If a tool tries something else, the model and the log get a clear answer, such as
`notes.py is not allowed to read /sdcard/DCIM. Its NEEDS let it read only in ~/notes.`
`NEEDS` is read without running the file. Without asking, a plugin can read what belongs
to the system and to Python, and the folder with the plugins, so that files can share code.

| | How it is enforced |
| --- | --- |
| Time, crashes, endless loops | The process is ended. The server is not affected. |
| Memory | `RLIMIT_DATA` in the kernel; if that has no effect, the server watches. |
| Network | *seccomp* in the kernel, also for programs that the plugin starts; single addresses by an audit hook. |
| Files, programs | An audit hook in Python. |
| Environment variables | They are not passed on. |

> **The sandbox protects against mistakes, not against malice.** Its purpose is that a
> model which passes a wrong path, or a tool with a bug, does no harm. Somebody who
> writes a plugin in order to break out can do so, for example with `ctypes`. Do not
> install plugins that you do not trust.

## Decisions worth knowing

**Plugins run in processes, because threads cannot be stopped.** This costs less than
one might think. Measured in the Termux userland:

| | Time | Memory |
| --- | --- | --- |
| Server with five plugins, first `tools/list` after its start | 76 ms | 20 MB |
| First call of a plugin, which starts its process | 37–39 ms | + 15 MB for up to a minute |
| Every further call | 0.4–0.9 ms | |

At most three such processes exist at a time, since Android 12 and later end programs
that have many. A waiting process does not wake up the phone.

**Arguments are repaired, but never invented.** Small models choose the right tool more
often than they get every type right. `"5"` becomes 5, `"yes"` becomes true, `"Kitchen"`
becomes the choice `kitchen`, and one text becomes a list where a list is expected. If
there is more than one way to read a value, the model gets an error that lists everything
that is wrong.

**The user can be asked.** `ctx.ask("Which day?", day=date)` shows a form and
`ctx.confirm("Delete 5 files?")` asks for permission. Clients of the current protocol
repeat the whole call with the answer, so the function runs again from the start: first
find out everything, then ask, then act. An answer counts only for exactly the question
that was asked. If the app in use cannot show a question, llama.cpp among them, a
notification with buttons appears on the phone. If the user says no, raise
`ToolError("Nothing was deleted.")`: in an ordinary result, small models overlook that,
and say that they have done it.

**The model's memory is precious.** Results are cut after 20 000 characters, with a note
that says so. `hallway check` tells how much of the model's memory each tool takes up in
every conversation, and what small models find hard about it.

**A model that is stuck cannot drain the battery.** After 120 calls per minute, a client
is told to wait.

**A mistake in a plugin does not take its tools away.** The last good version keeps
running until the file is in order. A plugin that changes is loaded anew, and its old
process ends.

**Without processes, there is a weaker fallback.** Apps on iOS, and some on Android,
cannot start programs. Plugins then run in threads of the server. `NEEDS` still applies,
and calls that take too long are interrupted, but memory is not limited, a crash ends the
server, and a call that hangs inside a system function cannot be stopped.

## Limits

| Limit | Default | Where to change it |
| --- | --- | --- |
| Time per call | 30 s | `@tool(timeout=...)`, `SandboxLimits(call_seconds=)` |
| Memory per plugin | 256 MB | `NEEDS["memory_mb"]`, `SandboxLimits(memory_mb=)` |
| Processes, and how long they wait | 3, 60 s | `SandboxLimits(max_processes=, idle_seconds=)` |
| Loading a plugin | 20 s | `SandboxLimits(start_seconds=)` |
| Result | 4 MB, 20 000 characters of text | `SandboxLimits(max_result_mb=)`, `Tools(max_text=)` |
| File that a plugin writes | 1 GB | `SandboxLimits(max_file_mb=)` |
| Calls per client | 120 per minute | `Tools(calls_per_minute=)` |

The memory limit is an upper bound: Android's memory allocator reserves more than it
uses, so a plugin may get an error earlier. Programs that a plugin starts are not covered
by it. While the user answers a question, the time does not count. Plugins that use each
other get one more process if there is none left.

## The command line

| Command | |
| --- | --- |
| `hallway serve` | Serves the program that started it. `--http` and `--socket` accept others. |
| `hallway new NAME -t TEMPLATE` | Creates a plugin. `--test` adds a test. |
| `hallway check [PLUGIN]` | Loads plugins; shows what they may do, what they cost and what could be better. |
| `hallway call TOOL NAME=VALUE ...` | Calls a tool the way a model does. Questions appear in the terminal. |
| `hallway tools` | Lists all tools. |
| `hallway disable TOOL`, `enable TOOL` | Hides a tool from models, and offers it again. |

Everything is kept in `~/.hallway`, or in the directory named by `--home` or
`HALLWAY_HOME`. Clients that connect over HTTP need the password in `~/.hallway/token`.

`hallway llama` starts llama.cpp with all tools, and `hallway chat` lets you talk with it:
see [Chat](07-chat.md). If you start `llama-server` yourself, add `--mcp-servers-config` with
this file:

```json
{"mcpServers": {"phone": {"command": "hallway", "args": ["serve"]}}}
```

If several apps use the tools, they can also share [one server in the background](06-mobile.md).

## Integration points

**Offer functions of your own application.** They run inside it, in a thread of their
own, and can use everything it has:

```python
from hallway import Hallway

app = Hallway("my-app", home="~/.my-app")
contacts = {"Ada": "555-0100"}


@app.tool(read_only=True)
def find_number(name: str) -> str:
    """Looks up a telephone number."""
    if name not in contacts:
        raise ToolError(f"There is nobody named {name}. I know: {', '.join(contacts)}.")
    return contacts[name]


with app, app.client() as client:  # or: app.run()
    print(client.call_tool("find_number", {"name": "Ada"}))
```

Without `home`, nothing is stored and there are no plugins. `app.server`, `app.registry`,
`app.sandbox` and `app.tools` are the parts it is made of, and `plugins=[...]` adds more
folders. [Your own apps](07-integration.md) says more about windows, event loops and other
programs.

**Add tools to an existing server:** `tools = server.mount(Tools(registry))`, then
`tools.add(function)` and `tools.remove("name")`, also while the server is running. The
function can be the method of an object, such as `tools.add(lamp.turn_on)`, and it can be
`async`.

**Write a tool as a class** if a function is not enough, for example to load something
once and use it in every call:

```python
from hallway import Tool


class Abbreviation(Tool):
    """Explains an abbreviation."""

    read_only = True

    def __init__(self) -> None:
        super().__init__()
        self.known = {"MCP": "Model Context Protocol"}

    def run(self, short: str) -> str:
        return self.known.get(short.upper(), "I do not know that one.")
```

**Return more than text:** `Image`, `Audio`, `Link` and `Embedded` stand for the other
kinds of content, also mixed in a list. A dict, a `TypedDict` or a dataclass becomes
structured data with an output schema. `Result` gives full control.

**Use the context** by adding a parameter named `ctx`: `ctx.data_dir`, `ctx.time_left`,
`ctx.progress(3, 10)`, `ctx.log("...")`, `ctx.ask(...)`, `ctx.confirm(...)`,
`ctx.sample(...)` to ask a language model, `ctx.emit(...)` to send an [event](07-events.md),
and `ctx.roots()`. If the client cannot do what a tool needs, the tool ends with an
explanation. `ctx.can_ask` and `ctx.can_sample` tell in advance, and `ctx.max_text` is how
many characters of a result there is room for.

**Use what the server offers** with `ctx.read(address)`, `ctx.call(tool, ...)` and
`ctx.fill(prompt, ...)`. They return a text with the data behind it, in `.data`. A tool that
is marked as reading only can only call others that are. See
[Prompt system](05-prompts.md#integration-points).

**Test a tool** without a server:

```python
from hallway.testing import FakeContext, run


def greet(ctx) -> str:
    """Greets the user."""
    answer = ctx.ask("What is your name?", name=str)
    return f"Hello {answer['name']}!"


ctx = FakeContext(answers=[{"name": "Ada"}])
assert run(greet, ctx=ctx).text == "Hello Ada!"
assert ctx.questions == ["What is your name?"]
```

`hallway.testing.load(path)` imports a plugin file for this purpose.

**Know what is going on:** `server.observe(callback)` reports every call as
`("tool", {"name": ..., "failed": ..., "ms": ...})`, and `app.sandbox.status()` lists the
processes. `app.sandbox.trim()` ends those that are waiting, to free memory.

**Add other kinds of things to plugins:** anything derived from `kit.item.Item` in a
plugin file is found, described and called the same way. Stages 4 and 5 use this for
resources and prompts.

## Tests

| Module | Covers |
| --- | --- |
| `test_03_kit` | Type hints, docstrings, results, templates |
| `test_03_tools` | Definitions, checks, repairs, questions, limits, changes while running |
| `test_03_sandbox` | Plugins with and without processes, limits, refusals, crashes, reloading |
| `test_03_cli` | All commands, every template with its own test, serving in all ways |
| `test_interop` | The official Python SDK as the client. Skipped unless it is installed. |

`python3 -m tests.conformance` runs the official conformance suite of the protocol, which
needs Node.js. All of its scenarios for tools pass, for `2026-07-28` and `2025-11-25`.
