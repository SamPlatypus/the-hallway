# Hallway

A local-first [Model Context Protocol](https://modelcontextprotocol.io) (MCP)
server framework for phones. It gives a language model that runs on your phone
access to local tools, files, databases and prompts, without any cloud service.

* **Python 3.10+, standard library only.** Nothing to compile on the phone.
* **Built for Android with Termux** and llama.cpp. It also runs on Linux.
* **MCP `2026-07-28` and all older versions back to `2024-11-05`,** which is what
  llama.cpp speaks.

## Status

The framework is built in seven stages. Each has its own document.

| Stage | | |
| --- | --- | --- |
| 1. [Foundation](docs/01-foundation.md) | JSON-RPC, stdio, Unix socket and HTTP transports, life cycle, client | done |
| 2. [Registry](docs/02-registry.md) | SQLite registry, discovery, versioned schemas | done |
| 3. [Tool system](docs/03-tools.md) | Tools, sandbox, hot reload, templates, the `hallway` command | done |
| 4. [Resource system](docs/04-resources.md) | Files, databases, web services and the phone as data, URI templates | done |
| 5. [Prompt system](docs/05-prompts.md) | Texts with gaps that are filled in with notes, data and answers of tools; steps for small models | done |
| 6. [Mobile adaptation](docs/06-mobile.md) | Folders by name, a server in the background, settings, battery and memory, `hallway doctor` | done |
| 7. Integration layer | Embedding, events, connectors, llama.cpp chat | |

## A first tool

Until there is a package to install, clone this repository and run the commands inside it.

```
python -m hallway new word_count
python -m hallway call word_count text="one two three"
python -m hallway serve
```

The first command writes `~/.hallway/plugins/word_count.py`, an ordinary Python function.
The last one serves it to an MCP client; [Tool system](docs/03-tools.md) shows how to
connect llama.cpp.

A model can also use what is on the phone. Nothing is shared unless you say so:

```
python -m hallway share documents: ~/budget.db phone
python -m hallway start
python -m hallway doctor
```

This shares a folder, a database and facts about the phone, starts a server in the background
that all apps can use, and looks for what could be wrong.
[Resource system](docs/04-resources.md) describes what a model can do with the data, and how to
offer some of your own. [Mobile adaptation](docs/06-mobile.md) is about the server.

Prompts are text files in `~/.hallway/prompts`. They can put in what is on the phone, and let
a small model work in steps. [Prompt system](docs/05-prompts.md) begins with an example that
plans your day.

## Tests

```
python -m unittest
```

No other package is needed, so they also run on the phone.
