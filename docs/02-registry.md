# Stage 2: Registry

What a server offers: definitions of tools, resources and prompts, where they come
from, which version they have, and how clients hear about changes.

## What it does

* Keeps every definition in one SQLite file, together with its earlier versions.
* Checks definitions before anybody can see them, and explains mistakes.
* Derives a version number for each definition from what changed in its schema.
* Finds definitions in the files of a directory and notices new, changed and deleted
  files while the server runs (*hot loading*).
* Finds the other servers that run on the device.
* Validates JSON values against JSON Schema 2020-12 and draft-07.

## How the parts fit together

```mermaid
flowchart LR
    files[(plugin files)] --> folder[folder.py]
    app([your application]) --> registry
    folder --> registry[registry.py]
    watch[watch.py] -- "something changed" --> registry
    registry --> definitions[definitions.py] --> schema[schema.py]
    schema --> regex[regex.py]
    schema --> formats[formats.py]
    registry <--> store[store.py] <--> db[(SQLite)]
    store --> compat[compat.py]
    registry --> listing[listing.py] --> client([clients])
    registry -- "list_changed" --> client
    servers[servers.py] <--> store
```

| Module | Responsibility |
| --- | --- |
| `registry/registry.py` | `Registry`: merges all sources into one catalog. `Entry`: one definition. |
| `registry/store.py` | The SQLite file: definitions, versions, settings, running servers. |
| `registry/definitions.py` | Checks definitions, and drops fields that older clients do not know. |
| `registry/schema.py`, `formats.py`, `regex.py` | JSON Schema validation. |
| `registry/compat.py` | Compares two versions of a definition. |
| `registry/references.py` | What `{"$ref": "#/$defs/Node"}` means. |
| `registry/folder.py`, `watch.py` | Finds definitions in files and notices changes. |
| `registry/servers.py` | Finds running servers. |
| `registry/listing.py` | `tools/list`, `prompts/list`, `resources/list` and `resources/templates/list`. |
| `registry/headers.py` | The `x-mcp-header` keyword. |

### From a file to the client

1. A *source* publishes entries. A source is a plugin file, a plugin package or your
   application. It is always replaced as a whole, so nobody sees half of an update.
2. The registry checks the definitions and compares them with the stored version.
3. All sources are merged into one sorted catalog. If two sources use the same name,
   the application wins over plugins, and the log says which one is hidden.
4. If the catalog looks different now, subscribed clients get a notification.

## Decisions worth knowing

**Starting does not run plugins.** What a file defines is stored with a checksum of its
content. The next start compares checksums and loads only files that changed.
Measured in the Termux userland, with 20 plugins that offer 40 tools:

| Process | First answer | Memory |
| --- | --- | --- |
| Server without a registry, answer to `initialize` | 27 ms | 12.9 MB |
| With 20 known plugins, answer to `tools/list` | 40 ms | 16.0 MB |
| The same on the very first start | 54 ms | 16.6 MB |

**Looking for changes is cheap enough to do it before every request** (0.1 ms for 20
plugins), so a changed file is always noticed. While a client is subscribed to changes,
the kernel reports them (*inotify*). Nothing polls, unless inotify is not available.

**A mistake does not take a tool away.** If a changed file cannot be loaded, its last
good version stays in use. `registry.status()["errors"]` and the log explain why.

**Versions follow from the schema.** Nobody has to remember to increase a number:

| Change | Example | Version |
| --- | --- | --- |
| Calls that worked may fail now | a new required parameter, a smaller maximum, a tool that is no longer read-only | 2.0.0 |
| More is possible | a new optional parameter, a wider type | 1.1.0 |
| Nothing a caller depends on | a better description | 1.0.1 |

For output schemas the direction is reversed: a result that may contain more than
before can surprise those who read it. The last 10 versions are kept:
`registry.history("tool", "search")`.

**The registry never stops a server.** A damaged file is renamed to `*.damaged` and
started anew. With a full disk or a read-only file, everything continues in memory. A
file written by a newer version is left alone.

**Error messages are written for language models.** A small model that calls a tool in a
wrong way needs to know what to change:

```
missing required property "query"
limit: expected integer, got string "5"
unknown property "Limit"; did you mean "limit"?
```

**Patterns cannot hang the server.** Python's `re` can take practically forever on
patterns such as `(\w+\s?)+$`, and it blocks all threads meanwhile. `regex.py` runs all
threads of a pattern side by side, so the time grows with the length of the text only,
and it follows the rules of JavaScript that JSON Schema asks for. Not supported are
back-references and look-behind, which cannot be matched that way.

**Schemas are never downloaded.** A `$ref` to another document is an error.

**Running servers are found without a heartbeat.** The record of a server that was
killed is recognised by its process id and start time, and removed by whoever looks next.
A server without a transport is not listed, because only its own program can use it.

## Limits

| Limit | Value |
| --- | --- |
| Size of a definition | 64 KiB |
| Schema: nesting, number of subschemas, steps per validation | 60, 5000, 500 000 |
| Pattern: steps per search | 1 000 000 (about 1 second) |
| Plugin: size of a file, files in a package | 1 MiB, 200 |
| Stored versions per definition | 10 |
| Definitions per page of a list | 100 |

The file must be in Termux's private storage or any other place that supports file
locks. Shared storage (`/sdcard`) may not; the registry then stays in memory.

## Integration points

**Publish definitions** from an application. This is the layer below Stage 3, where a
tool is simply a Python function:

```python
from hallway import Entry, Registry, Server
from hallway.registry import listing

registry = Registry("~/.hallway/registry.db")
server = Server("notes")
server.mount(registry)
listing.install(server, registry, "tool")

search = {
    "name": "search",
    "description": "Searches my notes",
    "inputSchema": {
        "type": "object",
        "properties": {"query": {"type": "string", "minLength": 1}},
        "required": ["query"],
    },
}
registry.publish("my-app", [Entry("tool", search)])
```

`publish` may be called again at any time and tells clients what changed. Every source
needs its own name; include the name of your application if programs share a file.

**Look things up:** `registry.get("tool", "search")` returns an `Entry` with
`definition`, `version` and the compiled `schema("inputSchema")`. Call
`registry.refresh()` before, to notice changed files.

**Keep private facts with a definition:** `Entry(..., extra={"seconds": 5})` is stored,
but clients never see it. `target` holds the function that does the work, and is not
stored.

**Find definitions in files of any kind:** `registry.add_folder(Folder(path, load,
suffix=".json"))`, where `load(path, fingerprint)` returns the entries of one file and a
dict of facts to remember about it. Override `Folder.bind` to set the `target` of entries
that were remembered. Files whose name starts with an underscore define nothing; they are
there for the others to use.

**Switch something off:** `registry.set_enabled("tool", "search", False)`. This is
remembered and also reaches other processes that use the same file. When it is on again,
`registry.enabled_since("tool", "search")` tells since when.

**React to changes:** `registry.on_change(callback)` gets a set such as `{"tools"}`.

**Find a running server and use it:**

```python
from hallway import Registry
from hallway.registry.servers import running

registry = Registry("~/.hallway/registry.db")
registry.open()
for server in running(registry.store, "notes"):
    with server.connect() as client:
        print(server.pid, client.list_tools())
```

**Validate your own data:**

```python
from hallway.registry.schema import Schema

schema = Schema({"type": "object", "required": ["name"]})
for problem in schema.problems({"nam": "x"}):
    print(problem)  # missing required property "name"
```

## Tests

| Module | Covers |
| --- | --- |
| `test_02_regex` | Pattern syntax, hostile patterns, random comparison with Python's `re` |
| `test_02_schema` | Validation, messages, both dialects, limits |
| `test_02_registry` | Definitions, versions, conflicts, paging, damaged files, full disk, several processes |
| `test_02_discovery` | New, changed, broken and deleted files, notifications, running servers |

The official JSON Schema test suite is not included because of its size. Point
`JSON_SCHEMA_SUITE` at a copy to run it. All required tests pass, except for those that
define their own meta-schema.
