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
| 3. Tool system | Tools, sandbox, hot reload, templates | |
| 4. Resource system | Files, databases, URI templates | |
| 5. Prompt system | Templates, context injection, chaining | |
| 6. Mobile adaptation | Paths, battery and memory, background service | |
| 7. Integration layer | Embedding, events, connectors, llama.cpp chat | |

## Tests

```
python -m unittest
```

No other package is needed, so they also run on the phone.
