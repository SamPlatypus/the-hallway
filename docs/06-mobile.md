# Stage 6: Mobile adaptation

A phone is not a small computer. Its folders are called differently, Android ends programs
that nobody sees, and battery and memory run out while somebody is using them. With this
stage, a server can live there: it knows the folders of the phone by name, runs in the
background, comes back after it was ended, and makes do with less when little is left.

## A server in the background in five minutes

Say once what clients may see, then start the server:

```
$ hallway share documents:letters
Shared: letters  documents:letters
$ hallway share --write ~/notes --phone
Shared: notes  ~/notes  (may be changed)
Shared: phone  battery, memory, storage
$ hallway start
Running since a moment ago, as process 14
  Socket   ~/.hallway/server.sock
  HTTP     http://127.0.0.1:8765/mcp  (password: hallway token)
  Offers   7 tools, 6 resources, 0 prompts
  Clients  0
  Memory   24 MB
```

`hallway chat` and `hallway llama` use this server without being told: see
[Chat](07-chat.md). If you start `llama-server` yourself, put this into the file for
`--mcp-servers-config`, and into the settings of any other client:

```json
{"mcpServers": {"phone": {"command": "hallway", "args": ["connect"]}}}
```

`hallway connect` passes on what the client says to the server in the background, and starts
that server if it is not running. So several clients can share one, and none of them has to
know what is shared.

After an update of Hallway, `hallway restart` lets the server use the new version. Two more
commands are worth running once:

* `hallway autostart on` starts the server together with the phone.
* `hallway doctor` tries everything and says what to do about what does not work. It also
  knows the switches in the settings of Android that matter.

## Folders by name

The folder *Documents* is `/storage/emulated/0/Documents` on most phones, `~/Dokumente` on a
German desktop, and a memory card has another name on every phone. These names always mean
the right folder:

| Name | On Android | On a computer |
| --- | --- | --- |
| `documents:` | `Documents` | What the desktop uses, or `~/Documents` |
| `downloads:` | `Download` | The same for `~/Downloads` |
| `pictures:`, `camera:` | `Pictures`, `DCIM` | `~/Pictures` |
| `music:`, `movies:`, `recordings:` | `Music`, `Movies`, `Recordings` | `~/Music`, `~/Videos`, `~/Recordings` |
| `shared:` | Everything that apps have in common | The home directory |
| `card:` | The first memory card, or drive that is plugged in | |

They work wherever a path does: in `hallway share`, in the settings, in the `NEEDS` of a
plugin, in prompts, and when a model calls `read_file`. More can follow, as in
`documents:letters/ada.txt`. So a plugin that was written on a computer also works on a phone.

Termux may only use these folders after `termux-setup-storage` was run once. If something
cannot be read, the message says whether that is the reason, or what else.

## One file with all settings

What you share is saved in `~/.hallway/config.json`. This is the deployment manifest: it
describes a server completely, so that it can start by itself. To move everything to another
phone, copy the folder `~/.hallway`. You need not edit the file, because `hallway share`,
`hallway plug` and `hallway config` do that, but you can:

```json
{
  "instructions": "My notes are in the folder notes, one file per day.",
  "folders": [
    "documents:letters",
    {"path": "~/notes", "write": true, "description": "My diary"}
  ],
  "databases": [{"path": "~/budget.db", "tables": ["spent"]}],
  "apis": {
    "lamps": {
      "url": "http://192.168.1.20/api",
      "headers": {"Authorization": "Bearer $LAMP_TOKEN"},
      "endpoints": {"status": "Which lamps are on"}
    }
  },
  "phone": ["location"],
  "model": true,
  "limits": {"timeout": 60},
  "background": {"http": false}
}
```

Everything is optional:

| Setting | Usually | |
| --- | --- | --- |
| `name` | `hallway` | How the server calls itself |
| `instructions` | | What a model should know about this server |
| `folders` | none | Folders that clients may read, each a path or `{"path", "name", "write", "description"}` |
| `databases` | none | SQLite databases, each a path or `{"path", "name", "description", "tables"}` |
| `apis` | none | Web services in the local network by name, each an address or `{"url", "description", "headers", "endpoints", "only_endpoints"}` |
| `phone` | off | Tells clients about battery, memory and storage. A list adds private things, such as `["location", "clipboard"]` |
| `model`, `model_key` | off | A language model that answers the steps of prompts, and its password. `true` is the one at `http://127.0.0.1:8080` |
| `plugins`, `prompts` | none | More folders with plugins and prompts |
| `builtin` | on | Whether to offer the tools `now` and `calculate` |
| `limits.timeout` | 30 | Seconds that a call may take |
| `limits.memory_mb` | 256 | Memory of a plugin, in megabytes |
| `limits.processes` | 3 | How many plugins may have a process at the same time |
| `limits.idle_seconds` | 60 | How long a process stays without work |
| `limits.calls_per_minute` | 120 | Calls of tools by one client; 0 stands for any number |
| `limits.max_text` | 20000 | Characters in the result of a tool |
| `power.saving_below` | 20 | Charge of the battery in percent at which the server starts to save energy |
| `power.hot_above` | 45 | Temperature of the battery in °C that has the same effect |
| `power.min_memory` | 8 | Percentage of free memory below which it saves memory |
| `background.http` | on | Whether apps and web pages can connect, or at which port |
| `background.password` | on | Whether they need the password that `hallway token` shows |
| `background.wake_lock` | off | Whether to keep the phone awake, which costs energy |
| `background.log` | `info` | How much to write into `server.log`: `debug`, `info`, `warning` or `error` |

The dots stand for groups. `hallway config limits.timeout 60` writes what the example has in
`limits`.

**Passwords do not belong into this file.** `hallway secret LAMP_TOKEN` asks for one and saves
it in a file that nobody else can read. `$LAMP_TOKEN` then stands for it in the settings, and
a plugin gets it if its `NEEDS` contain `"env": ["LAMP_TOKEN"]`.

**A server that is running follows the file.** Changes count from its next request on. If it
has to start again for one, it does so by itself, and clients do not notice.

## What happens if

| What happens | What clients notice |
| --- | --- |
| A client uses `hallway connect`, and no server is running | It starts one. |
| `hallway restart`, or a setting has changed | Nothing. Calls that are running are finished first, and all others go to the next server. |
| Android ends the server | The next request starts another one. A tool that was running reports an error, because nobody knows how far it got. Everything else is asked again. |
| Android ends the process of a plugin | The call reports it, and the next one starts another process. |
| `hallway stop` | The server stays stopped until a client asks for something. |
| Another app has the port already | Nothing for clients with `hallway connect`. `hallway status` shows the problem, and `hallway config background.http 9000` chooses another port. |
| The memory card is taken out | What is on it cannot be read. After it is back, it can. |
| There is a mistake in the settings, or in a plugin | The last good version stays. `hallway status` says what is wrong. |
| The storage is full | The server goes on, and keeps in memory what it cannot write. |

## Battery and memory

The server looks at battery and memory when it has something to do:

| When | What it does |
| --- | --- |
| The battery is at 20 % or less and not being charged, or it is hotter than 45 °C | One call at a time. Plugins run on the slow cores of the processor, which need less energy for the same work. Shared folders are looked at every 5 minutes instead of every 30 seconds. |
| Less than 8 % of the memory is available | One call at a time. At most one plugin has a process, which ends after 5 seconds without work instead of 60. |
| There is not enough memory for the process of a plugin | The call reports that at once, before Android ends something else. |

`hallway status` says when this is so. A tool that needs a lot of energy can refuse to work if
the battery is low and not being charged:

```python
from hallway import tool


@tool(min_battery=30)
def index_photos() -> str:
    """Finds out what is on all photos."""
    return "done"
```

The battery is known if the app *Termux:API* is installed. Without it, only the memory counts.

## Setting up Android

`hallway doctor` finds out which of these are still to do:

1. **Files:** run `termux-setup-storage` and allow the access. If Android 11 refuses it
   nevertheless, [take the permission away and give it again][storage].
2. **Battery, location, clipboard and more:** install the app *Termux:API* from where you got
   Termux, and run `pkg install termux-api`.
3. **Running in the background:** choose *Unrestricted* for Termux in the settings of Android,
   under *Battery*. Some makers of phones have [more switches like this][makers].
4. **Processes:** since Android 12, the system ends processes of apps if there are more than 32
   of them altogether, or if they use the processor a lot. That also hits language models, and
   shows as [*signal 9*][signal9]. From Android 14 on, the developer options have a switch
   against it, *Disable child process restrictions*.
5. **Starting with the phone:** run `hallway autostart on`, install the app
   [*Termux:Boot*][boot] from where you got Termux, and open it once.
   `hallway autostart on --every 30` also lets Android start the server again every 30
   minutes if it was ended. This needs *Termux:API*.

[storage]: https://wiki.termux.com/wiki/Termux-setup-storage
[makers]: https://dontkillmyapp.com
[signal9]: https://ivonblog.com/en-us/posts/fix-termux-signal9-error/
[boot]: https://wiki.termux.com/wiki/Termux:Boot

## How the parts fit together

```mermaid
flowchart LR
    llama([llama-server]) -- "stdin, stdout" --> connect[bridge.py: hallway connect]
    app([app or web page]) -- HTTP --> server
    connect -- server.sock --> server[daemon.py: the server]
    commands([start, stop, status, share]) --> control[control.py] -- server.sock --> server
    boot([Termux:Boot]) --> commands
    config[(config.json)] --> manifest[manifest.py] --> server
    server --> governor[governor.py] --> sandbox[processes of plugins]
```

| Module | Responsibility |
| --- | --- |
| `device/paths.py` | Places such as `documents:`, addresses that Android gives to apps, and why something cannot be read. |
| `device/governor.py` | `Governor`: watches battery and memory, and slows the server down. |
| `config.py` | `Config`: reads, checks and changes `config.json`, and describes all settings. |
| `manifest.py` | `Manifest`: makes a server out of the settings, and applies changes to a running one. |
| `home.py` | `Home`: where which file is. |
| `background/daemon.py` | The server in the background, and how it starts again. |
| `background/control.py` | Starts, stops and asks it from another process. |
| `background/bridge.py` | `hallway connect`. |
| `background/lock.py`, `logfile.py` | Only one server per home, and a log file that does not grow for ever. |
| `background/autostart.py` | Scripts for Termux:Boot and Android's scheduler. |
| `cli/settings.py`, `background.py`, `doctor.py` | The commands. |

## Decisions worth knowing

**Nothing wakes the phone up.** The server waits for the kernel to report a message or a change
of a file. In the measurement below, it did not wake up once in 8 seconds. Whatever is worth
looking at, such as the battery, is looked at when a request arrives. There is one timer: every
ten minutes the server sees whether its folder is still there, and ends if somebody has deleted
it. A phone that sleeps does not wake up for such a timer.

**A lock says that the server runs, and not a file with a number in it.** The kernel releases
the lock when the process ends, however that happens. A file would stay behind, and the server
would not start any more.

**To start again, the process replaces its program.** It keeps its number, so that a service
manager does not take it for a crash, and all the memory that has gathered is free again.

**A tool is never run twice.** `hallway connect` only repeats a call if the server certainly
has not begun it. Reading resources, filling in prompts and lists can be repeated without
harm.

**Clients on the socket need no password, those over HTTP do.** Android keeps the files of an
app away from other apps, and so the socket. But every app can connect to `127.0.0.1`.

**The phone may sleep.** A wake lock would keep the processor running all the time. Without
one, a server is just as fast whenever the phone is in use. Turn on `background.wake_lock` if
clients on other devices or long calls need it. Termux has only one lock for everything, so
when the server ends, it also gives back one that you have taken yourself.

**A server that Android has started can do as much as one that you have started.** Many programs
begin with a line such as `#!/usr/bin/env node`, and Android has no such file. In a session,
Termux loads a library into every program that finds the right one. What *Termux:Boot* or the
scheduler starts does not have it, and other MCP servers that you have plugged in would be
missing after the phone was started. So the server loads it by itself, if the phone allows it.

**A server of its own is still possible.** With `hallway serve` in place of `hallway connect`,
llama.cpp starts a server only for itself, with the same settings. If there is only this one
client, that needs less memory altogether.

Measured in the Termux userland on a computer; a phone takes longer:

| | Time | Memory |
| --- | --- | --- |
| `hallway start` until it can be used | 240 ms | 24 MB as long as it runs |
| `hallway connect` until the client knows the tools | 45 ms | 13 MB, of which 8 MB are its own |
| A call of a plugin at the socket, and through `hallway connect` | 0.6 ms, 0.9 ms | |
| A look at the settings, before every request | 0.003 ms | |
| A look at memory and battery, at most once per second | 0.04 ms | |

## Limits

* **Android has the last word.** Nothing can keep it from ending a program. The settings above
  make that rare, and the server comes back afterwards.
* **Not everything could be tried on a real phone.** The tests run in the userland of Termux,
  with the Python for Android, but on the kernel of a computer. What only a phone can show is
  whether Android reports changes on the shared storage, whether its scheduler and Termux:Boot
  start the server, and how much energy the slow cores save.
* The memory that counts as available contains the file of a language model that is mapped into
  memory. So there may be less than it seems while the model is working.
* `hallway autostart` needs Termux. Elsewhere, it shows what to write into the configuration of
  a service manager.
* An iPhone has no Termux. An app with Python in it can use the framework with HTTP, but there
  are no other processes, so plugins run inside the app. This has not been tried yet.

## The command line

| Command | |
| --- | --- |
| `hallway share [NAME=]PATH ...` | Shares folders, databases, `NAME=URL` for a web service, or `phone`. `--write` also allows changes, and creates a folder that does not exist. A name that was used before now stands for the new thing. Without anything, it lists what is shared. |
| `hallway unshare NAME ...` | Takes it back. |
| `hallway config [NAME [VALUE]]` | Shows all settings, explains one, or changes it. `--unset` goes back to the usual value. |
| `hallway secret [NAME]` | Asks for a password and saves it, or lists the names. |
| `hallway start`, `stop`, `restart` | What they say. `start --foreground` is for service managers. |
| `hallway status` | Whether it runs, what it offers, who is connected, and what is wrong. `--json` is for programs. |
| `hallway logs [-n LINES] [-f]` | Shows the log. `-f` goes on with what comes. |
| `hallway connect` | Connects a client on standard input and output with the server. |
| `hallway autostart [on\|off] [--every MINUTES]` | Starts the server with the phone. |
| `hallway doctor` | Looks for everything that could be wrong. |
| `hallway token [--new]` | Shows the password for HTTP, or invents another one. |

## Integration points

**Find a folder:** `expand_path` is `os.path.expanduser` for phones. It also understands the
`content://` addresses that Android's file manager gives to other apps, as far as they say
where the file is.

```python
import os

from hallway import expand_path

os.makedirs(expand_path("documents:letters"))
```

**Change the settings in a program.** They are checked, and a mistake raises a `ConfigError`
that says what is wrong:

```python
from hallway.config import Config
from hallway.home import Home

place = Home("~/.my-app")
place.create()
config = Config.read(place.config)
config.add("folder", {"path": "documents:letters", "write": True})
config.set("background.http", False)
config.write()
```

**Follow the settings in your own application.** A server from `Hallway.from_home` does what the
file says, also when it changes. Whatever you add in the program comes on top:

```python
from hallway import Hallway

app = Hallway.from_home(place.path)


@app.tool(min_battery=30)
def index_letters() -> str:
    """Finds out what the letters are about."""
    return "done"


with app, app.client() as client:  # or: app.run()
    client.call_tool("write_file", {"path": "letters/ada.txt", "text": "Dear Ada"})
```

**Use the server in the background,** together with all its other clients:

```python
from hallway import background

background.start(place.path)  # nothing happens if it is running
with background.client(place.path) as client:
    letter = client.call_tool("read_file", {"path": "letters/ada.txt"})
    assert letter["content"][0]["text"] == "Dear Ada"
facts = background.status(place.path)
assert facts["offers"]["tools"] == 8
background.stop(place.path)
```

**Know how the phone is:** `app.governor.status()` has the battery and the memory, and
`app.governor.saving` and `tight` the reasons for saving energy and memory, or an empty text.
`server.observe(callback)` reports changes as `("power", {"saving": ..., "tight": ...})`.
`Hallway(governor=False)` does without all this, for example on a computer.

**Let a service manager run it.** `hallway start --foreground` stays in the terminal, and starts
again when it gets the signal `SIGHUP`. This is a `run` script for *termux-services*:

```
#!/data/data/com.termux/files/usr/bin/sh
exec hallway start --foreground
```

## Tests

| Module | Covers |
| --- | --- |
| `test_06_paths` | Places on Android, Linux and iOS, addresses of Android, and what cannot be read |
| `test_06_config` | The settings, following their changes, the commands |
| `test_06_power` | Battery, heat and memory |
| `test_06_background` | Starting, stopping, starting again, crashes, `hallway connect` with clients of both eras, the log, the lock, autostart |
| `test_06_doctor` | What `hallway doctor` finds |

The background tests really start servers, end them in the middle of a call, and look at what
the clients notice.
