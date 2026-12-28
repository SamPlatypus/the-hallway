# Stage 7: Connectors

A plugin is a function that runs when it is needed. A connector stays in touch with something:
another MCP server, a program, a device in the network, the phone itself. Once it is plugged in,
everything it offers appears among the other tools, resources, prompts and events, with its name
in front.

## Five minutes

**The phone.** This needs the app Termux:API and its package (`pkg install termux-api`):

```
$ hallway plug phone
Plugged in: phone (phone)
  phone_notify      Shows a notification on the phone.
  phone_speak       Says something aloud.
  phone_flashlight  Turns the flashlight on or off.
  phone_remind      Timer, alarm clock and reminders, also for another day.
  phone_copy        Copies a text, so that the user can paste it into any app.
  phone_open        Opens a web page, a place on the map or a file in its app.
  phone_share       Shows the apps that can take a text or a file. The user picks one and sends it.
There is more: hallway plug phone also=vibrate,volume,brightness,photo,sms,call
```

**Another MCP server.** What stands behind `--` is the command that starts it:

```
$ hallway plug notes -- python3 notes_server.py
Plugged in: notes (Notes 1.2)
  notes_add     Adds a note.
  notes_search  Searches all notes.
  1 resource
```

**A program,** without writing any code. The model fills in what stands in `{ }`:

```
$ hallway plug play 'run=termux-media-player play {file}' 'arguments.file={"format": "path"}'
Plugged in: play (program)
  play  Runs termux-media-player.
$ hallway call play file=music:Autumn.mp3
Now Playing: Autumn.mp3
```

**A device in the network** that has a web service, such as a lamp:

```
$ hallway plug lamp http://192.168.1.20 'requests.switch=PUT /light/{room}/{state}'
Plugged in: lamp (web)
  lamp_switch  PUT /light/{room}/{state} of http://192.168.1.20
$ hallway call lamp_switch room=kitchen state=off
{"state": "off", "attributes": {"brightness": 60}}
```

`hallway plug` tries each of them at once and says what is wrong, for example that a program is
not installed. It writes what works into `config.json`, and a server that runs in the background
has it a moment later. `hallway unplug lamp` takes it away again.

## What can be plugged in

`hallway plug` lists all kinds, and `hallway plug --about KIND` shows the settings of one. A
setting is given as `NAME=VALUE`. One inside of another has a dot, as in
`headers.Authorization=…`, and `NAME=` without a value removes it. Calling the command again
changes only what it mentions.

### The phone

| Setting | |
| --- | --- |
| `tools`, `also` | Which tools a model gets. `also` adds some that are not there otherwise |
| `language` | In which `phone_speak` speaks, such as `en` or `de-AT` |
| `photos` | Where new photos go, usually `pictures:Hallway` |
| `events` | What becomes an event: `battery`, `charging`, `wifi`, `notifications` |
| `every` | Seconds between two looks for these events, usually 60 |

`photo`, `sms` and `call` ask you **every single time**, whatever else you have allowed, because
they reach other people, cost money or are private. If nobody can be asked where the question
comes up, a notification with buttons appears instead. `open` and `share` only take files that
you have [shared](04-resources.md).

| Event | Its data |
| --- | --- |
| `phone.battery` | `percent`, `charging`, after each change by 5 % |
| `phone.charging` | `on`, `percent` |
| `phone.wifi` | `connected`, `name` |
| `phone.notification` | `app`, `title`, `text` of each new one, except those of Termux |

`remind` takes a text, as people say it:

| Such as | What happens |
| --- | --- |
| `in 20 minutes`, `1 h 30 min`, `in half an hour` | The clock app starts a timer |
| `at 07:30`, `at 8 in the evening`, `tomorrow morning`, `at midnight` | The clock app sets an alarm, as long as it is within the next 24 hours, which is all that it knows |
| `on Tuesday at 10:30`, `January 12`, `in 3 days`, `next week` | The calendar shows a new entry. **You have to save it** |

A part of a day without a time means 8:00, 13:00, 18:00 or 20:00 (morning, afternoon, evening,
night). A day without a time becomes an entry for the whole day.

Android asks for permissions the first time, and some of them are special:

* Timers, alarms, entries for the calendar, web pages and files are opened by Termux, and what is
  shared is shown by Termux:API. Android 10 and later only allow that from the background if the
  app has the permission *Display over other apps*. If it is missing, the tool says so.
* Events about notifications need the *notification access* for Termux:API.
* The name of the Wi-Fi network needs the permission for the *location*.

What a model may **know** about the phone, such as the battery or the time zone, is another
matter: that is `hallway share phone`.

### Another MCP server

| Setting | |
| --- | --- |
| `command`, `args`, `env`, `cwd` | The program, its arguments and variables, and the folder in which it runs |
| `url`, `headers` | Or its address, such as `http://192.168.1.5:8765/mcp`, and what to send along |
| `socket` | Or the Unix socket on which it listens |
| `protocol` | `legacy` or a version, if trying them out does not work |

These are the entries that other programs have for their MCP servers. If its documentation says
"add this to your settings", copy that:

```
$ hallway plug --json '{"mcpServers": {"notes": {"command": "python3",
    "args": ["notes_server.py"], "env": {"API_KEY": "${input:api-key}"}}}}'
notes: there is no variable API_KEY. Set it with: hallway secret API_KEY
```

Without a text behind it, `--json` waits for you to paste one. Passwords stay out of the settings
that way: `$API_KEY` is filled in from `hallway secret`, in all settings except `run`.

**It only runs while somebody uses it.** The list of what it offers is remembered, so it need
not run for that. The first call starts it, and after a minute without any (`idle_seconds`) it
is ended. If the server is ended by Android, the next call starts it again. A call that only
reads is repeated in this case, any other is not, since nobody knows how far it came.

**Questions reach you.** If a tool of the other server wants to ask you something, or asks for an
answer of a language model, that is passed on, also between old and new versions of the protocol.
In the same way, clients learn at once if its tools or resources change while it runs.

Many servers are written for Node.js or for `uv`, both of which Termux has (`pkg install
nodejs-lts` or `uv`). `npx` and `uvx` get the server from the internet the first time. A server
in the internet cannot be plugged in.

### A program

| Setting | |
| --- | --- |
| `run` | The program and its arguments |
| `description` | What a model reads about it. Worth writing |
| `arguments` | A description or a JSON Schema for each `{place}` |
| `input` | What the program reads, such as `{text}` |
| `cwd`, `env` | The folder in which it runs, and its variables |
| `read_only`, `destructive` | Whether it changes nothing, or can destroy something |

| In `run` | |
| --- | --- |
| `{room}` | What the model gives for `room` |
| `{loud:--volume=100}` | This text if `loud` is true, otherwise nothing |
| `[-ss {start}]` | Left out if `start` is not given |
| `{{room}}` | Really `{room}` |

```
$ hallway plug convert 'run=ffmpeg -i {file} [-ss {start}] {result}'
```

`"format": "path"` in `arguments` means that a model can say `documents:letters/bill.pdf` and
the program gets the complete path. If the program prints a picture or a sound, the model gets
that. If it fails, it gets the last lines of what the program has said. Every line appears as
progress until then.

**No shell is involved,** so nobody can smuggle in a second command with a `;`. A value cannot
begin with a `-` either, because the program would take it for an option, and a place inside of
`sh -c "…"` is refused. If you need more than one program, write a [plugin](03-tools.md).

An idea for people with the app Tasker: `run='am broadcast -a hallway.{action} --es text {text}'`
sends something that a profile there can wait for. Neither this nor MacroDroid has been tried.

### A web service

| Setting | |
| --- | --- |
| `url` | Its address on the phone or in the local network |
| `requests` | The tools by name. `GET /state` is enough, an object can say more |
| `openapi` | Or where the service describes itself, such as `/openapi.json` |
| `headers` | What to send with every request, such as `Bearer $LAMP_TOKEN` |

```json
{
  "url": "http://192.168.1.20",
  "headers": {"Authorization": "Bearer $LAMP_TOKEN"},
  "requests": {
    "state": {
      "request": "GET /light/{room}",
      "description": "Tells how a lamp is set",
      "result": {"on": "state", "level": "attributes.brightness"}
    },
    "dim": {
      "request": "POST /light/{room}",
      "description": "Sets how bright a lamp is",
      "json": {"brightness": "{level}"},
      "arguments": {"level": {"type": "integer", "minimum": 0, "maximum": 100}}
    }
  }
}
```

This is how it looks in `config.json`, and `hallway plug lamp --json` takes it as well. `json`,
`form` or `text` is what is sent. `result` picks what matters from a long answer, so that it fits
into the memory of a small model: `attributes.brightness` is one value, `*.name` one of each
entry, and an object or a list are several.

With `openapi`, each request in the description of the service becomes a tool:

```
$ hallway plug heating http://192.168.1.30 openapi=/openapi.json
Plugged in: heating (web)
  heating_list_rooms       Lists the rooms and how warm they are
  heating_set_temperature  Sets how warm a room should be
$ hallway call heating_set_temperature room=kitchen degrees=45
The arguments for heating_set_temperature are not right:
- degrees: must be at most 30; got 45.0
```

### A folder and a clock

They have no tools. They only send [events](07-events.md), and only while a server is running.

```
$ hallway plug scans folder path=downloads: 'pattern=*.pdf'
$ hallway plug morning clock at=07:00 days=mon-fri
```

| Setting of `folder` | |
| --- | --- |
| `path`, `pattern` | Which files, such as `*.pdf,*.jpg` |
| `deep` | Whether folders inside belong to it |
| `every` | Also look after so many seconds, if changes are not noticed |

It sends `scans.added`, `scans.changed` and `scans.removed` with `path`, `name` and, unless the
file is gone, `size`. That is also done for what has happened while no server was running. A file
counts when nobody has written to it for a second, and unfinished downloads do not count.

| Setting of `clock` | |
| --- | --- |
| `at` | A time of day or several |
| `every` | Or again and again, such as `30m`, counted from midnight |
| `days` | Such as `mon-fri` or `sat,sun` |
| `max_late` | How late it may be, usually `1h` |

It sends `morning.due`, with the time that was `planned` and how `late` it is in seconds. **A
sleeping phone does not wake up for it.** It is late then, or left out if it would be too late.
For more accuracy, the server has to keep the phone awake, which uses up the battery: [`hallway
config background.wake_lock on`](06-mobile.md). The alarm clock of the phone itself rings in
time: `phone_remind`. What was planned for the hour that is missing when the clock is put forward
happens an hour later.

This plugin tells you what has arrived, with a tool of the phone:

```python
from hallway import Context, on

NEEDS = {"tools": ["phone_notify"]}


@on("scans.added")
def new_scan(name: str, ctx: Context) -> None:
    """Tells the user about a new document."""
    ctx.call("phone_notify", title="New document", text=name)
```

### What every kind has

| Setting | |
| --- | --- |
| `use` | Its kind, if the other settings do not say it already |
| `prefix` | What the names of its tools begin with, usually its own name |
| `tools` | Only these tools. As an object, each one with a description of yours |
| `also` | Tools that are only there if they are named |
| `resources`, `prompts` | Whether to offer them at all |
| `timeout` | Seconds until a call is ended |
| `idle_seconds` | Seconds until a connection that nobody uses is closed, 0 for never |
| `disabled` | Leaves it unplugged, but in the settings |

**Choose the tools.** A small model gets confused by more than about a dozen, and the
descriptions of many servers are long. `hallway plug` warns if there are too many.
`tools=search,add` picks two, and with an object you can write what fits your model:

```
$ hallway plug notes 'tools={"search": "Looks something up in my notes"}'
Plugged in: notes (Notes 1.2)
  notes_search  Looks something up in my notes
```

The same thing can be plugged in twice, under two names: `hallway plug kitchen http://…` and
`hallway plug bedroom http://…`.

## A connector of your own

`hallway new bell --template connector --test` creates one with a test. It is a class in the
folder `connectors` of the home. This one is for a smart home with MQTT. It uses the programs of
the package `mosquitto`, which Termux has:

```python
"""The smart home over MQTT. It needs the package mosquitto."""

import json
import subprocess
from typing import Annotated

from hallway import Connector, Field, ToolError, tool


class Mqtt(Connector):
    """The devices of a smart home."""

    sends = ("message",)

    broker: Annotated[str, Field("Where it is in the network, such as 192.168.1.5")]
    listen: Annotated[list[str], Field("What becomes an event")] = ["#"]

    @tool(destructive=False)
    def publish(
        self,
        topic: Annotated[str, Field("Such as home/lamp/set")],
        message: Annotated[str, Field("Such as on")],
    ) -> str:
        """Sends a message to a device."""
        command = ["mosquitto_pub", "-h", self.broker, "-t", topic, "-m", message]
        done = subprocess.run(command, capture_output=True, text=True, timeout=10)
        if done.returncode:
            raise ToolError(f"It could not be sent: {done.stderr.strip()}")
        return "It is sent."

    def watch(self) -> None:
        topics = [word for topic in self.listen for word in ("-t", topic)]
        command = ["mosquitto_sub", "-h", self.broker, "-R", "-F", "%j", *topics]
        self._program = subprocess.Popen(command, stdout=subprocess.PIPE, text=True)
        for line in self._program.stdout:
            message = json.loads(line)
            self.emit("message", topic=message["topic"], text=message["payload"])
        raise ConnectionError("the broker is gone")

    def close(self) -> None:
        self._program.terminate()
        self._program.wait()
```

As `~/.hallway/connectors/mqtt.py`, it is plugged in like all others, and a plugin with
`@on("mqtt.message")` learns what happens at home:

```
$ hallway plug mqtt broker=192.168.1.5 listen=home/#
Plugged in: mqtt (mqtt)
  mqtt_publish  Sends a message to a device.
  sends mqtt.message
$ hallway call mqtt_publish topic=home/door message=open
It is sent.
$ hallway events
02:08:03  mqtt.message  topic=home/door  text=open  (mqtt)
```

| You can write | |
| --- | --- |
| Attributes with a type hint | Its settings. They are checked, and needed unless they have a value |
| Methods with `@tool`, `@resource`, `@prompt`, `@on` | What it offers |
| `open()` | Connects. Runs before the first use, and again after a failure |
| `watch()` | Waits for changes. Runs all the time on a thread of its own, while there is a server |
| `close()` | Disconnects |
| `is_alive()` | Whether the connection still works |
| `follow(uris)` | Clients want to know when these resources change. They hear about each once at the beginning, because it may have changed before |
| `facts()` | What `hallway plug NAME` and `hallway status --json` say about it |

| And use | |
| --- | --- |
| `self.emit("message", topic=…)` | Sends the event `mqtt.message` |
| `self.updated(uri)` | A resource has changed |
| `self.add(function, …)`, `self.remove(name)` | Offers something that is only known when it is open |
| `self.wait(60)` | Pauses in `watch()`. It is true when it is time to stop |
| `self.lost("…")` | The connection is broken |
| `self.data_dir`, `self.notes` | A folder for files, and small facts to remember |
| `self.shared_file(name)` | The path of a file that a model may use. With `exact=True`, similar names do not count |
| `self.log` | Appears in `hallway logs` |

Any of these methods can be `async`. They all share one event loop, so a tool can use what
`open()` has opened. [Integration](07-integration.md) has the details.

A class in an installed package can be used as well: `hallway plug lamp my_lamps:Lamp`.

## How the parts fit together

```mermaid
flowchart LR
    settings[(config.json)] --> manager[Connectors]
    app([app.connectors.plug]) --> manager
    manager --> mcp[McpServer] <-- client of ours --> server([another MCP server])
    manager --> program[Program] --> run([a program])
    manager --> web[WebService] --> http([a service in the network])
    manager --> phone[Phone] --> api([Termux:API])
    manager --> own[your own class]
    manager -- tools, resources, prompts --> registry[(Registry)]
    manager -- "what happens" --> events[(Event bus)]
```

| Module | Responsibility |
| --- | --- |
| `connectors/base.py` | `Connector`: what all of them have in common, and their settings |
| `connectors/manager.py` | `Connectors`: opens, watches, closes, tries again, and gives everything its name |
| `connectors/kinds.py` | Which kind the settings mean |
| `connectors/mcp.py`, `relay.py`, `foreign.py` | Another MCP server; its questions; making sure that its definitions do no harm |
| `connectors/program.py`, `forms.py` | A program, and what `{ }` and `[ ]` mean |
| `connectors/web.py`, `openapi.py` | A web service, and its description |
| `connectors/phone.py`, `folder.py`, `clock.py` | The phone, a folder and a clock |

## Decisions worth knowing

**Nothing has to be there when the server starts.** A lamp without power must not keep the notes
from working. What a connector offered the last time is in the registry, so clients see it before
the connection is open. Whoever calls a tool of a lamp without power is told so, and the next
call tries again. One with a `watch()` is opened again by itself after 1 second, then 2, 4 and
so on, up to 5 minutes. `hallway status` and `hallway doctor` say what does not work.

**Only one server watches.** Several servers can have the same home, because each program that
uses one over stdio starts its own. If all of them reported a new file, it would be handled
several times. So one of them does, and the next one takes over when it ends.

**Names cannot be taken over.** Tools of the application and of plugins come first. If another
server has a tool with the same name, the name in front keeps them apart.

**Circles are found.** Two servers that are plugged into each other would start one another until
the phone gives up. Each one tells the programs it starts who has started it, and refuses to be
its own source.

**Local only.** Addresses in the internet are refused, and so are redirects to another server.
A model cannot send your notes somewhere by accident. What a program does that you have plugged
in is up to that program.

**One tool for timers, alarms and the calendar.** It takes a text, such as `in 20 minutes` or `at
07:30`. With two tools, Gemma 3 with 4 billion parameters set the alarm clock for "Remind me in 20
minutes", and to a time that it had made up. With one, it did the right thing for 14 of 15 requests
instead of 11 or 12. Numbers for hours, minutes and seconds were worse than a text as well: 9
minutes became 9 seconds. The model often repeats what the user has said, so the tool understands
`this evening` and `on Saturday night at 9`, and it matters which examples it is shown: before
`tomorrow at 18:00` was among them, "tomorrow at 6 in the morning" became January 1. Of 30 requests
in all kinds of words, 26 lead to the right thing now. The others: two for more than one alarm
("every day at 8"), and two without a word such as *remind*, *timer* or *alarm* ("Let me know in 45
seconds").

Measured on a computer, as a tool of a Hallway server that is plugged into another one:

| | Time |
| --- | --- |
| A call, on top of what the tool itself needs | 1 ms |
| A question to the user and back | 2–6 ms |
| Until a server is ready after its first call: one with Hallway, one of npm, one with the official Python SDK | 0.1 s, 0.2 s, 0.45 s |
| Until a new file in a folder becomes an event | 1.1 s, one of which is for waiting whether more comes |

## Limits

* **A connector is not isolated.** It has to keep a connection open, so it runs in the process of
  the server and may do whatever you may do, unlike a [plugin in its sandbox](03-tools.md). A
  program or another MCP server is a process of its own, with your rights as well. Only plug in
  what you trust.
* The phone connector was written after the source code of Termux:API and tried with stand-ins
  for its programs. That it does the right thing on a real phone still has to be checked, above
  all timers, alarms and entries for the calendar (each app is different) and the buttons in
  notifications.
* An alarm rings once. For "every day at 8" there is the clock app itself, or a [`clock`
  connector](#a-folder-and-a-clock) with a plugin that shows a notification.
* Without a flash, the flashlight only shows a message on the screen, and the model believes that
  it has worked. Whether an SMS has arrived is not known either.
* The old HTTP transport of MCP with two addresses (HTTP+SSE) is not supported. Neither are
  *tasks*, an extension for tools that run for a long time.
* `ctx.elicit` of the official Python SDK 2.4 asks in a way that the current version of the
  protocol does not have any more. A server that uses it needs `protocol=legacy`.
* `openapi` needs version 3, and takes at most 200 requests.
* A folder with more than 20,000 files is not watched completely. Whether Android reports changes
  in the shared storage is not certain, so a folder there is also looked at every 5 minutes.

## The command line

| Command | |
| --- | --- |
| `hallway plug` | What is plugged in, and which kinds there are |
| `hallway plug NAME KIND [SETTING=VALUE ...]` | Plugs something in. The kind can be left out if it is the name |
| `hallway plug NAME ADDRESS` | Another MCP server, or with `requests` or `openapi` a web service |
| `hallway plug NAME -- COMMAND ...` | Another MCP server that is a program |
| `hallway plug --json [TEXT]` | Takes over the settings of another program |
| `hallway plug … --anyway` | Also if it does not work right now, such as a lamp that is off |
| `hallway plug --about KIND` | All settings of a kind |
| `hallway unplug NAME ...` | Takes something away. Its data folder stays |
| `hallway new NAME --template connector` | A connector of your own, with `--test` for its test |
| `hallway check NAME` | What could be better about it |

Everything is under `connectors` in `config.json`, which can also be edited by hand.

## Integration points

**In an application.** `plug` takes a connector, or settings as in `config.json`, and works while
the server is running, too:

```python
import sys

from hallway import Hallway

app = Hallway("my-app")
app.connectors.plug("hello", {"run": [sys.executable, "-c", "print('Hello!')"]})

with app, app.client() as client:
    assert client.call_tool("hello")["content"][0]["text"] == "Hello!"
    assert app.connectors.status()["hello"]["state"] == "open"
    app.connectors.unplug("hello")
```

`app.connectors.status()` and `.problems()` are for a window with settings, and
`.refresh("hello")` opens it again.

**Test a connector** like a plugin, without a server. `run` calls a tool, `wait_for` waits for an
event, and `emit` sends one:

```python
from hallway.testing import plug


class Counter(Connector):
    """Counts up."""

    start: int = 0

    def open(self):
        self.number = self.start

    @tool
    def up(self) -> str:
        """Counts one up."""
        self.number += 1
        self.emit("changed", number=self.number)
        return f"It is {self.number}."


with plug(Counter, start=5) as counter:
    assert counter.run("up").text == "It is 6."
    assert counter.wait_for("changed").data == {"number": 6}
```

**A server in the background** opens a connector again with
`hallway.background.refresh("lamp")`, for instance after a new password.

## Tests

`test_07_connectors` covers settings, names and the whole life of a connector, `test_07_servers`
other MCP servers (old and new, as a program, at a socket and over HTTP, questions, circles,
crashes), `test_07_programs` programs, web services and OpenAPI, `test_07_phone` the phone with
stand-ins for its programs, `test_07_triggers` folders and clocks, `test_07_plug` the commands,
and `test_interop` a server with the official Python SDK.
