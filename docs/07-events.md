# Stage 7: The event bus

Tools do something when a model asks for it. Events are for everything that happens by itself:
the battery is low, a download has arrived, somebody is at the door. Whoever notices it sends an
event, and whoever cares about it is called. They need not know each other, need not run at the
same time, and can be plugins, scripts, web pages or other apps.

## Five minutes

This plugin writes down who was here. `hallway new porch --template event` creates it:

```python
import os
import time

from hallway import Context, Event, on


@on("porch.visit")
def remember(name: str, event: Event, ctx: Context) -> None:
    """Writes down who was here."""
    when = time.strftime("%Y-%m-%d %H:%M", time.localtime(event.time))
    with open(os.path.join(ctx.data_dir, "visits.txt"), "a", encoding="utf-8") as file:
        file.write(f"{when}: {name}\n")
```

Now anything can send the event, for example the shell:

```
$ hallway emit porch.visit name=Ada
porch.remember was called (30 ms)
$ hallway events
15:54:46  porch.visit  name=Ada  (shell)
```

If a server is running, it calls the function. Otherwise `hallway emit` does so itself, so that
this also works in scripts of Tasker or Termux:Boot.

## Sending

| From | How |
| --- | --- |
| A shell, or an app that can start programs | `hallway emit lamp.on room=kitchen`, or `--json '{"room": "kitchen"}'` |
| A plugin | `ctx.emit("lamp.on", room="kitchen")` |
| An app that can use HTTP | `POST /api/events/lamp.on` with `{"room": "kitchen"}` |
| A Python program with a server | `app.events.emit("lamp.on", room="kitchen")` |
| Any other Python program | `EventLog("~/.hallway/events").emit("lamp.on", {"room": "kitchen"})` |

The name of an event consists of words with dots between them. Its data are an object of JSON
with up to 64 KB. Larger things belong into a file, and the event says where it is.

A plugin named `lamp.py` can send everything that begins with `lamp.`. Anything else it has to
declare, like all that it uses: `NEEDS = {"events": ["window.open"]}`.

The server itself sends `hallway.power` when it begins or ends to save energy or memory, with
the reasons in `saving` and `tight`.

## Receiving

| Where | How |
| --- | --- |
| In a plugin or an application | A function with `@on("lamp.on")`, or `@app.on("lamp.on")` |
| In a client of the protocol | It subscribes to `events://recent` or `events://recent/lamp.*`. Somebody has to allow that: `hallway config events.share lamp.*` |
| In an app or web page | `GET /api/events` with `Accept: text/event-stream`, or with `?wait=60` for those that only know ordinary requests |
| In a shell | `hallway events 'lamp.*' --follow --json` |
| In a Python program | `for event in EventLog("~/.hallway/events").follow("lamp.*"):` |

A `*` stands for any letters, so `lamp.*` is everything about lamps, and `*` is everything.

**A handler is like a tool.** Its parameters are the data of the event, by their names, and they
are checked and converted in the same way. It may leave out what it does not need. A parameter
named `event` is the event itself, with its `name`, `time`, `source` and `data`, and `ctx` is
what tools get as well: it can call tools, read resources, ask the model, and send more events.

```python
from hallway import on


@on("battery.low", "phone.battery", timeout=60, max_age=600)
def save_energy(ctx: Context, percent: int = 100) -> None:
    """Switches the lamps off when the phone has to save energy."""
    if percent < 15:
        ctx.emit("lamp.off", room="all")
```

**It is called once for each event, one after the other,** and also for what has happened while
no server was running. That may be up to an hour ago, because usually it does more harm than
good to switch on the light much later. `max_age` says how many seconds it may be, or `None` for
any time.

**Somebody has to be there.** Handlers run while a server does. The one in the background is the
best choice: `hallway start`.

## How the parts fit together

```mermaid
flowchart LR
    shell([hallway emit]) --> log
    plugin([ctx.emit]) --> log
    http([POST /api/events]) --> log
    log[(events/events.db)] -- "the kernel tells who waits" --> bus[EventBus]
    bus -- one after the other --> handlers["@on functions, in the sandbox"]
    bus --> listeners[app.events.listen]
    bus --> resource["events://recent, for MCP clients"]
    bus --> stream["/api/events, for apps"]
```

| Module | Responsibility |
| --- | --- |
| `events/event.py` | `Event`: its name, data and time, and which patterns stand for it. |
| `events/journal.py` | `EventLog`: the file that remembers what has happened, and how far each handler has come. |
| `events/handler.py` | `@on` and `Handler`: from the data of an event to the parameters of a function. |
| `events/bus.py` | `EventBus`: calls handlers and tells everybody who listens. |
| `events/shared.py` | Events as resources for clients. |
| `events/http.py` | Events for apps that do not speak MCP. |

Handlers live in the registry next to tools and prompts. So they are found in plugins the same
way, can be switched off with `hallway disable porch.remember`, and `hallway check` shows them.
What happens until `hallway enable porch.remember` is not meant for it.

## Decisions worth knowing

**Events go through a file, not through a connection.** Android ends programs whenever it likes.
With a file, nothing is lost when the receiver is not there, no program has to run before the
others, and a script needs no password. Only programs of the same user can read and write it,
which on Android means: those in Termux.

**Waiting costs nothing.** The kernel reports that the file has changed. Nobody looks at it
again and again.

**At most once.** The log remembers that a handler gets an event before it is called. If the
process dies in the middle, the event is not repeated, because nobody knows how much was done
already: a message would be sent twice. The error is kept, and `hallway events --handlers`
shows it.

**Several servers share the work.** If two servers have the same home, only one of them calls
the handlers of the plugins. When it ends, the other one goes on where it has stopped.

**No endless loops.** If a handler sends an event whose handler sends an event, and so on, that
ends after 8 in a row. The error says why.

**Handlers do not get in the way.** They have threads of their own, so that a tool never waits
for a handler. When the battery or the memory runs low, there is only one at a time.

**What only reads cannot send events.** Something could change as a result. So a tool with
`read_only=True` cannot do it, just as it cannot call tools that change something.

Measured in the Termux userland on a computer; a phone takes longer:

| | Time |
| --- | --- |
| Sending an event from a Python program | 0.03 ms |
| Until a plugin has it, if a server is running | 1.6 ms |
| 200 events in a row, one after the other through a plugin | 0.2 s |
| `hallway emit` if a server is running, and if not | 60 ms, 165 ms |

A server that waited for events did not wake up once in 8 seconds.

## Limits

* The last 1000 events are kept (`events.keep`). A handler that was away for longer misses what
  was removed.
* No client is waiting for a handler. So when it asks something with `ctx.ask` or `ctx.confirm`,
  the question appears as a notification on the phone. If nobody answers within a minute, that
  counts as a no. Without the package `termux-api`, a handler cannot ask at all.
* Apps outside of Termux need HTTP, or something that starts a program in Termux, such as
  Termux:Tasker. They cannot open the file.
* Whether Android reports changes of the file at once also while the phone sleeps has not been
  tried on a real phone. While it sleeps, no program runs at all, so handlers are called when it
  wakes up.

## The command line

| Command | |
| --- | --- |
| `hallway emit EVENT [NAME=VALUE ...]` | Sends an event. Without a server, it also calls the handlers and shows how that went; `--no-wait` leaves them to the next server. `--source` says who has sent it. |
| `hallway events [EVENT ...]` | Shows the last events. `-f` goes on with what happens, `-n` says how many, and `--json` is for programs. |
| `hallway events --handlers` | Who waits for what, how often they were called, and their last error. |
| `hallway new NAME --template event` | A plugin that reacts to an event, with `--test` for its test. |

Two settings belong to it:

| Setting | Usually | |
| --- | --- | --- |
| `events.share` | off | Events that clients may see: a list such as `["lamp.*"]`, or `true` for all |
| `events.keep` | 1000 | How many events are remembered |

## Integration points

**In an application,** with or without a home:

```python
from hallway import Hallway

app = Hallway("my-app")
seen = []


@app.on("lamp.*")
def note(event: Event, room: str = "") -> None:
    seen.append((event.name, room))


with app:
    app.events.emit("lamp.on", room="kitchen")
    app.events.wait(5)  # until everything was dealt with that has happened so far
assert seen == [("lamp.on", "kitchen")]
```

**Listen without being a handler.** Nobody remembers how far a listener has come, which is right
for a window that shows what is going on. `last=` begins after the event with that number:

```python
with app:
    stop_listening = app.events.listen(print, "door.*")
    stop_listening()
```

**In another program,** that need not have a server:

```python
from hallway import EventLog

log = EventLog("~/.hallway/events")
log.emit("backup.done", {"files": 12})
assert [event.name for event in log.recent("backup.*")] == ["backup.done"]
last = log.last_id()  # and the next time: log.after(last, ("backup.*",))
log.close()
```

**Over HTTP.** Every answer has the number of its last event, with which the next question can
go on. A stream continues by itself where it was interrupted, if the app sends `Last-Event-ID`,
as web browsers do:

```
$ curl -H "Authorization: Bearer $(hallway token)" "localhost:8765/api/events?name=lamp.*&limit=1"
{"events":[{"id":7,"name":"lamp.on","data":{"room":"kitchen"},"time":"…"}],"last":7}
```

**Test a handler** without a server. The data are checked as in reality:

```python
import tempfile

from hallway.testing import FakeContext, handle

ctx = FakeContext()  # with a temporary data_dir
handle(remember, "porch.visit", ctx=ctx, name="Ada")
with open(os.path.join(ctx.data_dir, "visits.txt"), encoding="utf-8") as file:
    assert file.read().endswith(": Ada\n")
```

## Tests

`test_07_events` covers names and patterns, the file (also when it is damaged, or written by
several programs at once), handlers in applications and plugins, what happens while no server is
running, two servers with the same home, loops, listeners, resources, HTTP and the commands.
