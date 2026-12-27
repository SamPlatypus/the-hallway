# Stage 4: Resource system

Resources are data with an address, such as `file:///storage/emulated/0/Documents/todo.txt`
or `db://shop/customers/7`. This stage lets clients read files, SQLite databases, local
web services and facts about the phone, and lets plugins and applications offer data of
their own. Many clients only know tools, llama.cpp among them, so the same data can also
be reached with tools.

## Sharing data in five minutes

Say what may be seen when you start the server:

```
$ hallway serve --read documents: --write notes=~/notes \
      --database ~/budget.db --phone
```

| Option | What clients can do | Tools for models |
| --- | --- | --- |
| `--read [NAME=]DIR` | Read and search the files in a folder | `list_files`, `read_file`, `search_files` |
| `--write [NAME=]DIR` | Also create and change text files | `write_file`, `add_line`, `change_line` |
| `--database [NAME=]FILE` | Query an SQLite database | `query_database` |
| `--phone` | See battery, memory, storage and the model of the phone | `phone_status` |
| `--phone clipboard,location` | Also see private things, each by its name | `read_resource` |
| `--api NAME=URL` | Ask a web service on this phone or in the local network | `read_resource` |

Nothing is shared without such an option. The other private things are `wifi`,
`contacts`, `notifications`, `messages` and `calls`. They need the app *Termux:API* and
its permissions.

`documents:` is the folder with this name on every phone. `hallway share documents:` instead of
the option shares it for good. [Mobile adaptation](06-mobile.md) describes both.

`hallway chat --write notes=~/notes` lets a model on the phone use them: see
[Chat](07-chat.md). If you start `llama-server` yourself, put the same options into the file
for `--mcp-servers-config`:

```json
{"mcpServers": {"phone": {"command": "hallway", "args": ["serve", "--write", "notes=/data/data/com.termux/files/home/notes", "--phone"]}}}
```

### Your own data

`hallway new diary --template resource` starts a plugin with this in it:

```python
import os
from datetime import date

from hallway import Context, resource


def days(ctx: Context) -> list[str]:
    """The days that have an entry, the last one first."""
    return sorted((name[:-4] for name in os.listdir(ctx.data_dir)), reverse=True)


@resource("diary://{day}", index=days, watch="{day}.txt")
def diary(day: date, ctx: Context) -> str:
    """What was written on a day."""
    with open(os.path.join(ctx.data_dir, f"{day}.txt"), encoding="utf-8") as file:
        return file.read()
```

The variable in the address becomes an argument, with the type that the function asks
for. `index` lets apps list what there is, and with `watch` they are told when an entry
changes. `hallway resources` lists what can be read, and `hallway read diary://2026-05-12`
reads it.

## How the parts fit together

```mermaid
flowchart LR
    app([an app]) -- "resources/read" --> feature[resources/feature.py]
    model([a model]) -- "read_resource" --> bridge[bridge.py] --> feature
    model -- "read_file, query_database, ..." --> shared
    feature -- "which one is it?" --> template[protocol/uri_template.py]
    feature -- "are the values allowed?" --> checks[checks.py]
    feature --> own([your resource])
    feature --> shared
    subgraph shared [shared data]
        files[files.py]
        databases[databases.py]
        api[local_api.py]
        phone[phone.py]
    end
    kernel([Android]) -- "a file has changed" --> updates[updates.py] -- "resources/updated" --> app
```

| Module | Responsibility |
| --- | --- |
| `protocol/uri.py`, `uri_template.py` | Addresses, and templates (RFC 6570) in both directions: from values to an address and back. |
| `resources/resource.py` | The decorator `@resource` and the base class `Resource`. |
| `resources/feature.py` | `Resources`: answers `resources/list`, `resources/templates/list` and `resources/read`. |
| `resources/checks.py` | Converts and checks what takes the place of a variable. |
| `resources/sharing.py` | `app.share`, and with `cli/sharing.py` the options above. |
| `resources/files.py`, `file_tools.py`, `search.py` | Folders. |
| `resources/change.py` | Finds the line that a model means, and changes nothing else. |
| `resources/databases.py` | SQLite databases. |
| `resources/local_api.py` | Web services nearby. |
| `resources/phone.py`, `device/` | Facts about the phone, from Android's own files and from Termux:API. |
| `resources/bridge.py` | The tools `read_resource` and `list_resources`. |
| `resources/updates.py` | Notices changes and tells the clients that asked for it. |
| `registry/completion.py`, `kit/choices.py` | Suggests values while somebody types. |

### From an address to the data

1. The address is brought into its usual form. Models write a space instead of `%20`,
   and capital letters in odd places.
2. If a resource has exactly this address, it is the one. Otherwise the templates are
   tried, and the one with the most fixed text wins.
3. The values are converted and checked like the arguments of a tool. One that could lead
   out of a folder, such as `../secret`, is refused before the function sees it.
4. The function runs, in the sandbox if it belongs to a plugin.
5. Text is sent as text, bytes in Base64, and everything else as JSON. If there is no
   such thing, because the function returned `None` or found no file, the client gets the
   error that its version of the protocol has for that.

## Decisions worth knowing

**Resources are for apps, tools are for models.** In the protocol, a person picks a
resource and the app hands it to the model. Where an app cannot do that, the model needs
tools. So files and databases come with tools made for the purpose, and everything else
can be read with `read_resource`. That one appears only if there is something that no
other tool reaches, because each tool takes up some of a small model's memory.

**Whatever is clear enough is accepted.** Small models forget the folder, the ending of a
file or half of its path. `dentist`, `notes/dentist.md` and `"/dentist.md"` all lead to
the file if there is only one of that name. If not, the answer says what there is: *There
is no notes/dentst.md. Did you mean notes/dentist.md?*

**A model cannot destroy a file by accident.** `write_file` only creates new files, unless
the model asks to replace one. All tools that write are marked as destructive, so that apps
ask their user. The old text of a changed file is kept in the server's own folder, and at
any moment there is either the old or the new file, never half of one. What is not text is
never overwritten. A path such as `/etc/hosts` is refused, and not taken for a file of that
name in the shared folder.

**There is one tool for each verb.** To tick off an entry of a list, a small model without
a better way writes the whole file again. Gemma 3 4B lost all other entries in 5 of 12 such
requests, and did only 3 of them right. With `add_line` and `change_line` it does 10 of 12
right, as does Gemma 4 E2B, and no entries have disappeared.

**A line is found the way people name it.** *dentist* means `- [ ] call the dentist about
Thursday` if no other line fits, and *I have returned the library books* means `- [ ] return
the library books`. What the new text leaves out stays: `[x] call the dentist` ticks the box,
and Thursday is still there. If several lines fit, or none, the answer lists those that are
closest, and nothing changes. What stands on a list already is not added again, because a
model that tries this usually wants to take it off.

**Some things are never shared.** Hidden files, because programs keep passwords there.
Links that lead out of the folder. And the folder of the server itself: a model that could
write a plugin could do everything.

**Databases can only be read,** and three things see to it: SQLite opens the file for
reading only, it is told to refuse changes, and every step of a statement is checked
before it runs. A query ends after 10 seconds. An application can also share only some
tables. In that case `WITH` is refused in databases that have views, since a clever
statement could otherwise read a table that is not shared.

**Private things have to be named.** `--phone` alone says nothing about a person.

**Web services have to be nearby.** An address in the internet is refused, also if a local
name leads there or a service redirects to it. This is a way to local data, not a way out
of the phone. Only `GET` is possible: whatever changes something should be a tool, about
which the user is asked.

**One report too many is better than one too few.** A file may change in the very moment in
which a client subscribes to it. Nobody can tell then whether the client has read the old or the
new text, so it is told once more.

**There is no search index.** It would have to be kept up to date all the time, and reading
the files is fast enough. The best results come first (BM25, the formula of most search
engines), and a question such as *When is my appointment with the dentist?* works as a
search. Measured in the Termux userland on a computer, with notes of 2 KB; a phone takes
longer, above all on shared storage:

| | 1000 files | 5000 files |
| --- | --- | --- |
| `search_files` | 24 ms | 108 ms |
| `list_files`, those that changed last | 6 ms | 23 ms |
| `read_file` with the path, or only the name | 1.6 ms, 7 ms | 1.6 ms, 28 ms |
| `resources/list`, one page | 4 ms | 4 ms |

Two folders, a database and the phone add 13 ms to the start of the server, and 1 MB.

**Waiting costs no energy.** Files are only watched while a client wants to know about
them, and then the kernel reports changes. In the measurement, the server did not wake up
once in 8 seconds, and told the client about a new file after 0.1 seconds. On shared
storage, Android may not report what other apps do, so the server also looks there every
30 seconds.

## Limits

| Limit | Default | Where to change it |
| --- | --- | --- |
| Reading a resource | 30 s | `@resource(timeout=...)`, `Resources(timeout=)` |
| File read at once as a resource | 4 MB; more in parts, with `?start=1&lines=500` | `app.share.folder(max_bytes=)` |
| Text that a tool returns at once | 16 000 characters, and how to get the rest | `Hallway(max_text=)`, minus 500 |
| Picture that `read_file` shows | 10 MB | |
| Files listed, and searched | 1000, and 20 000 or 8 s | |
| Old versions that are kept | 50, up to 20 MB | |
| Rows for a model, and in a page of a table | 50, and 100 (up to 1000 with `?limit=`) | |
| Answer of a web service | 2 MB, 10 s | `app.share.api(max_bytes=)` |
| Folders watched for a list | 300 | |

A folder on the shared storage of Android needs `termux-setup-storage` once. Android does
not let other apps look into `Android/data`.

## The command line

| Command | |
| --- | --- |
| `hallway resources [SEARCH]` | Lists everything that clients can read. |
| `hallway read ADDRESS` | Reads a resource the way an app does. `> file` saves pictures and the like. |
| `hallway disable ADDRESS`, `enable ADDRESS` | Hides a resource from clients, and offers it again. |

The options for sharing work with every command that uses the server, for example
`hallway call search_files text=dentist --read ~/notes`.

A file in a shared folder also has a short name, the name of the folder and the path inside:
`hallway read notes/todo.md --read ~/notes`. Prompts, `ctx.read(...)` in a plugin and the tool
`read_resource` know it as well.

## Integration points

**Share something from your own application.** This is also possible while the server
is running:

```python
import sqlite3

from hallway import Hallway

home = os.path.expanduser("~/.my-app")
os.makedirs(home + "/notes")
with sqlite3.connect(home + "/shop.db") as db:
    db.execute("CREATE TABLE customers (id INTEGER PRIMARY KEY, name TEXT)")
    db.execute("INSERT INTO customers VALUES (1, 'Ada')")
    db.execute("CREATE TABLE passwords (customer INTEGER, password TEXT)")
db.close()

app = Hallway("my-app")
app.share.folder(home + "/notes", "notes", write=True, description="What I must not forget")
app.share.database(home + "/shop.db", tables=["customers"])
app.share.api(
    "lamps",
    "http://192.168.1.20/api",
    endpoints={"status": "Which lamps are on"},
    headers={"Authorization": "Bearer secret"},  # clients never see it
)
```

**Offer data of your own application.** The function runs inside it and can use
everything it has:

```python
contacts = {"Ada": {"phone": "555-0100"}, "Grace": {"phone": "555-0101"}}


@app.resource("contacts://{name}", index=lambda: sorted(contacts), fresh=60)
def contact(name: str) -> dict[str, str] | None:
    """Telephone numbers."""
    return contacts.get(name)  # None: there is no such resource


with app, app.client() as client:  # or: app.run()
    [found] = client.read_resource("contacts://Ada")
    assert found["text"] == '{"phone": "555-0100"}'
    names = client.complete({"type": "ref/resource", "uri": "contacts://{name}"}, "name", "gr")
    assert names == ["Grace"]
```

`fresh` is how many seconds a client may use what it has read. `title`, `mime_type`,
`audience` and `priority` tell apps more about a resource. `size` and `icons` exist too.

**Suggest values** with `choices={"size": ["small", "large"]}`, or with a function. It
receives what it has parameters for: `value`, which is what was typed so far, `ctx`, and
the other variables by their names. Enums and `Literal` are suggested without that, and so
is everything in an `index`.

**Say that something has changed:** `app.resources.updated("contacts://Ada")`, or
`ctx.updated(...)` in a plugin. With `watch="~/notes/{name}.txt"` the server finds out by
itself.

**Write a resource as a class** if a function is not enough:

```python
from hallway import Resource


class Prices(Resource):
    """What things cost."""

    uri = "prices://{product}{?currency}"

    def __init__(self) -> None:
        super().__init__()
        self.known = {"tea": 3.5, "coffee": 4.0}

    def index(self) -> list[str]:
        return list(self.known)

    def read(self, product: str, currency: str = "EUR") -> str | None:
        price = self.known.get(product)
        return None if price is None else f"{price:.2f} {currency}"


app.resources.add(Prices)
```

An index that is too long for one piece can be read page by page: see `enumerate` in
`resources/files.py`.

**Test a resource** without a server:

```python
from hallway.testing import read

assert read(Prices, "prices://tea?currency=CHF").text == "3.50 CHF"
```

**Use templates on their own:**

```python
from hallway.protocol.uri_template import Template

rows = Template("db://shop/{table}{?limit,offset}")
assert rows.match("db://shop/customers?limit=5") == {"table": "customers", "limit": "5"}
assert rows.expand({"table": "old orders", "limit": 5}) == "db://shop/old%20orders?limit=5"
```

A template in which two variables cannot be told apart, such as `{a}{b}`, is refused with
an explanation when it is added.

**Know what is going on:** `server.observe(callback)` reports everything that is read as
`("resource", {"uri": ..., "failed": ..., "ms": ...})`.

**Do without the additional tools** if your clients know resources:
`Hallway(resource_tools=False)`.

## Tests

| Module | Covers |
| --- | --- |
| `test_04_uri` | Addresses and templates |
| `test_04_resources` | Functions and classes, lists, suggestions, updates, plugins, the tools for clients without resources |
| `test_04_files` | Folders: reading, searching, writing, and everything that must stay closed |
| `test_04_data` | Databases, web services, the phone, the commands |

Expanding and matching templates was also checked with the official examples of RFC 6570.
All scenarios for resources in the official conformance suite pass, for `2026-07-28` and
`2025-11-25`.
