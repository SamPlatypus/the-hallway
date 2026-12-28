# Hallway

A server framework for the [Model Context Protocol](https://modelcontextprotocol.io) (MCP) that
runs completely on a phone. It gives the language model on your phone access to your notes,
databases, reminders and lamps, to other apps, and to whatever you write in Python. No cloud
service is involved.

```
$ hallway chat
gemma-4-E2B-it-Q4_0.gguf with 11 tools. /help shows more.
> Set a timer for the pasta, 9 minutes
→ phone_remind(label="pasta", when="in 9 minutes")
  The timer rings in 9 minutes: pasta.
I've set a timer for the pasta in 9 minutes.
> Add eggs to my shopping list
→ add_line(path="notes/shopping.md", text="eggs")
May I do this? [y]es, [n]o, [a]lways: y
  Added "eggs" to notes/shopping.md.
I've added eggs to your shopping list.
```

* **All of MCP:** tools, resources and prompts, in version `2026-07-28` and the four before it,
  back to `2024-11-05`, which llama.cpp speaks. Over standard input and output, Unix sockets and
  HTTP.
* **Python 3.10 or later, and nothing else.** There is nothing to compile on the phone, and
  nothing to download but this.
* **Made for a phone:** tools run in a sandbox with limits for time and memory. The server needs
  24 MB, comes back when Android has ended it, and does less when the battery or the memory runs
  low.
* **Made for small models:** mistakes in arguments are repaired, results are short, failures are
  said honestly, and a chat asks you before it changes anything.
* **Made to be extended:** new tools count at once, without a restart. Other MCP servers,
  programs and web services are plugged in with one command, and other apps can use everything
  over HTTP.

## On your phone

1. Install [Termux](https://f-droid.org/packages/com.termux/), and *Termux:API* from the same
   source.
2. In Termux, install Hallway. The last command asks Android for access to your files:

   ```
   pkg install python git llama-cpp termux-api
   git clone https://github.com/SamPlatypus/the-hallway
   pip install ./the-hallway
   termux-setup-storage
   ```

3. Get a language model, and start it. This one has 3.4 GB, and needs 2 GB of memory:

   ```
   llama download -hf ggml-org/gemma-4-E2B-it-GGUF:Q4_0
   hallway llama
   ```

4. In a second session of Termux, say what the model may use, and talk with it. *Notes* is a
   folder in your documents:

   ```
   hallway share --write notes=documents:Notes
   hallway plug phone tools=flashlight,remind,notify
   hallway start
   hallway chat
   ```

`hallway doctor` tries everything, and says what to do about what does not work, such as the
switches in Android's settings. `hallway autostart on` brings the server back when the phone was
off.

[Chat](docs/07-chat.md) says more about models, pictures, speaking, and the page in the browser.

## A tool of your own

```
hallway new word_count
hallway call word_count text="one two three"
```

The first command writes a file into `~/.hallway/plugins`. That is all it takes: a server that
is running offers the tool at once. Such a file can be as short as this:

```python
from hallway import tool


@tool(read_only=True)
def word_count(text: str) -> int:
    """Counts the words of a text."""
    return len(text.split())
```

There are templates for files, databases, web pages, questions to the user, prompts, events and
connectors. `hallway check` shows what a model may find hard about a tool.

## With other programs

| | |
| --- | --- |
| A client for MCP | `hallway connect` as its program, or `http://127.0.0.1:8765/mcp` |
| llama.cpp | `hallway llama` sets it up, or see [Tool system](docs/03-tools.md#the-command-line) |
| Automation apps, widgets, web pages | [One request](docs/07-integration.md#plain-addresses) for a tool, a file or an event |
| Chat apps for the protocol of OpenAI | [`http://127.0.0.1:8765/v1`](docs/07-chat.md#in-other-chat-apps) |
| A program in Python | [`Hallway` inside of it](docs/07-integration.md#inside-a-python-program), with or without `asyncio` |
| Other MCP servers, programs, web services, devices | [`hallway plug`](docs/07-connectors.md) |

## The documents

Each stage of the framework has a document with an example to begin with, how it works, why it
was made this way, its limits, all commands and settings, and how to build on it.

| Stage | |
| --- | --- |
| 1. [Foundation](docs/01-foundation.md) | JSON-RPC, transports, life cycle, the client |
| 2. [Registry](docs/02-registry.md) | What there is, in SQLite: discovery, versions, schemas |
| 3. [Tool system](docs/03-tools.md) | Tools, the sandbox, templates, the `hallway` command |
| 4. [Resource system](docs/04-resources.md) | Files, databases, web services and the phone as data |
| 5. [Prompt system](docs/05-prompts.md) | Texts that fill themselves in, and work in steps |
| 6. [Mobile adaptation](docs/06-mobile.md) | Folders, the server in the background, one file with all settings, battery and memory |
| 7. Integration layer | [Chat](docs/07-chat.md) with a model on the phone, [Connectors](docs/07-connectors.md), [Events](docs/07-events.md), and [Your own apps](docs/07-integration.md) |

```mermaid
flowchart TB
    subgraph clients [Who uses it]
        chat([hallway chat]) ~~~ llama([llama.cpp]) ~~~ mcp([MCP clients]) ~~~ apps([other apps])
    end
    clients -- "stdio, socket, HTTP" --> server[Server]
    server --> registry[(Registry)]
    registry --> tools[Tools] & resources[Resources] & prompts[Prompts]
    tools --> sandbox[Plugins in the sandbox]
    tools --> connectors[Connectors] --> others([servers, programs, services, the phone])
    resources --> data[(Files, databases)]
    connectors -- what happens --> events[Event bus] --> sandbox
```

## Safety

* Nothing is shared unless you say so. What is private, such as the clipboard or the location,
  has to be named one by one.
* Shares, connectors and models have to be on the phone or in the local network. Addresses in
  the internet are refused. Only a plugin that declares it can reach further.
* The sandbox protects against mistakes, not against malice. Only install plugins, and only plug
  in servers and programs, that you trust.
* Every app on a phone can reach a port of another one. So all of them need a password, except
  at the socket, which only Termux can open.

## What has been tried, and what has not

The tests run on Linux with Python 3.10 to 3.14, and in the userland of Termux, which has
Python 3.14 for Android. The conformance suite of the protocol passes, and the official SDK for
Python works with the server and with the client. The documents were written with real models in
llama.cpp.

**Nobody has tried it on a real phone yet.** What only a phone can show is listed in each
document under *Limits*: timers, alarms and notifications, how fast a model is, and what Android
ends when.

## Tests

```
python -m unittest
```

They need no other package, so they also run on the phone. Without installing anything,
`python -m hallway` inside of this folder is the same as `hallway`.
