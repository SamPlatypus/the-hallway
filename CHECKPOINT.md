# Checkpoint, 2026-12-25 (06:25 UTC)

The work is paused on request. This file records where it stands, so that it can go on from
the repository alone. It can be deleted when the work goes on.

## In short

* **Stages 1 to 6 are finished:** code, tests and documents.
* **Stage 7 has all of its code and tests, but is not finished.** Two of its four documents are
  missing, one needs small corrections, and the closing checks have not been run.
* **The final verification has not begun.**
* Everything is in this commit. No program of this work is running any more.
* The complete test suite has **not** been run on this state, only the parts named
  [below](#what-was-checked-and-when). Two tests in `tests/test_docs.py` fail until the missing
  documents exist.

| Stage | State | Commit | Document |
| --- | --- | --- | --- |
| 1. Foundation | done | `ef1657b` | [01-foundation](docs/01-foundation.md) |
| 2. Registry | done | `37c786f` | [02-registry](docs/02-registry.md) |
| 3. Tool system | done | `195d70f` | [03-tools](docs/03-tools.md) |
| 4. Resource system | done | `71445a6` | [04-resources](docs/04-resources.md) |
| 5. Prompt system | done | `29e42ed` | [05-prompts](docs/05-prompts.md) |
| 6. Mobile adaptation | done | `b4a0742` | [06-mobile](docs/06-mobile.md) |
| 7a. Chat with the local model | code and tests written, two checks open | `4cb1d9d` to this one | **missing:** `docs/07-chat.md` |
| 7b. Connectors | done | the same | [07-connectors](docs/07-connectors.md), four places to correct |
| 7c. Event bus | done | `4cb1d9d` | [07-events](docs/07-events.md) |
| 7d. API for existing apps | code and tests written | `4cb1d9d` | **missing:** `docs/07-integration.md` |
| Final verification | not begun | | |

## What is finished

1. **Foundation.** JSON-RPC 2.0, transports for stdio, Unix sockets and Streamable HTTP, start,
   stop and restart, a client. MCP `2026-07-28` and all versions back to `2024-11-05`.
2. **Registry.** SQLite, discovery in folders, JSON Schema, versions of definitions.
3. **Tools.** Functions with type hints become tools. Sandbox processes with limits for time and
   memory, a fallback without processes, hot reload, templates, `hallway new`, `check`, `call`.
4. **Resources.** Folders, SQLite databases, local web services and the phone as data, URI
   templates, search, updates.
5. **Prompts.** Templates with expressions, notes and answers of tools inside, steps, parts.
6. **Mobile.** Paths by name, server in the background, start with the phone, settings, less work
   when battery or memory are low, `hallway doctor`.
7. **Integration,** as far as it goes: `hallway llama` and `hallway chat` for Gemma in llama.cpp,
   `/v1` for chat apps, voice, pictures; connectors for the phone, other MCP servers, programs,
   web services, folders and a clock; events; embedding with and without asyncio, REST, OpenAPI.

### New in this commit

* **Pictures.** `@photo.jpg` in a question works with photos up to 10 MB, and chat apps can send up
  to 32 MB to `/v1` if they know the password. The model hears that it sees the picture already.
  Before, it opened the same file again, or another one. If a tool returns a picture that the model
  has in front of it, it is not looked at again.
* **Calls next to a picture.** There Gemma leaves out the first signs of a call. The grammar and the
  reading of answers know that form now, and the chat template puts pictures first.
* **Reminders for another day.** `phone_remind` understands `on Tuesday at 10:30` or `January 12`.
  The alarm clock knows only the next 24 hours, so later ones open the calendar with a prepared
  entry, which the user has to save.
* **`hallway chat QUESTION` in scripts** no longer waits forever if nobody writes to its input. It
  goes on after 3 seconds. With `-` behind the question it waits.

## What comes next, in this order

1. **Complete what this commit began.**
   * `docs/07-connectors.md`: `phone_remind` can use the calendar now (lines 18, 90, 425 and 448).
   * Run `test_07_api`, `test_07_cli` and mypy again. They ran before the last changes in
     `hallway/chat/agent.py`.
   * With the real model: a question about a photo through the whole `hallway chat`, and the rest of
     the questions about reminders (two of eight were seen with the final wording, both right).
   * The changed chat template with the llama-server of Termux itself.
2. **Write `docs/07-chat.md`.** The measurements for it are [below](#measurements-for-the-documents).
3. **Write `docs/07-integration.md`:** embedding, `with app` and `async with app`, the rules for
   `async` functions, REST, OpenAPI, `/v1`, events over HTTP.
4. **Bring the rest up to date:** row 7 in the README, `RUNNABLE` and `test_settings` in
   `tests/test_docs.py`, additions to documents 01 to 04 and 06 (resuming streams, `ctx.max_text`,
   questions as notifications, `ctx.emit`, the templates `event` and `connector`, `async` functions).
5. **Run all checks:** the complete suite, ruff, mypy, Python 3.10 to 3.14, Termux, the conformance
   suite, the official SDK, the package, the diagrams. Then commit "Stage 7: Integration layer".
6. **Final verification:** conformance for both generations of the protocol, the official SDK as a
   client and as a plugged-in server, Gemma through llama.cpp, the web page of llama.cpp in a
   browser, Termux. Installation in Termux described in the README.

## What was checked, and when

| When | What | Result |
| --- | --- | --- |
| This state | `test_07_phone`, `test_07_chat` | 89 tests, all passed |
| This state | ruff (format and rules) | no findings |
| Before two texts in the code were changed | mypy, strict, 191 files | no findings |
| Before two texts in the code were changed | `test_07_triggers`, `test_07_plug` | 37 tests, all passed |
| Before the hint about pictures | `test_07_api`, `test_07_cli` | 60 tests, all passed in their last runs |
| After the change of the HTTP server | `test_01_http`, `test_04_files` | passed, 1 skipped |
| Earlier in Stage 7, on older code | the complete suite | 1333 tests, 5 skipped. Failed: the expected ones about documents, and one with a race that has been corrected since |
| End of Stage 6 | the complete suite, Python 3.10 to 3.14, and 3.14 in the Termux userland | 931 tests each, all passed |
| End of Stage 6 | conformance suite, 2026-07-28 and 2025-11-25 | 37 of 37 required and 3 of 3 others; 30 of 30 and 1 of 1 |

There are 1363 tests now.

## What nobody has checked yet

Nothing has run on a real phone. Termux ran inside a Linux computer, with stand-ins for the programs
of Termux:API. These points need a phone:

* all tools of the phone connector, above all timers, alarms and the calendar, because each clock and
  calendar app is different, and the buttons in notifications;
* whether the background service survives, and whether Termux:Boot and the job scheduler start it;
* whether changes of files are reported on the shared storage, and while the phone sleeps;
* speed and memory of the model, and which cores are the fast ones.

macOS and iOS are untested too. No license has been chosen. An official "Gemma 3B" does not exist, so
Gemma 3 with 1 and 4 billion parameters and Gemma 4 E2B were used.

## File tree

269 files with 75,469 lines, without this one: 45,164 in the package, 27,490 in the tests, 2,673 in
the documents. The number behind each name is its number of lines.

* **`/`** (3 files, 142 lines): The project itself.
  `.gitignore` 17, `README.md` 63, `pyproject.toml` 62

* **`docs/`** (8 files, 2,673 lines): One document per stage.
  `01-foundation.md` 233, `02-registry.md` 207, `03-tools.md` 317, `04-resources.md` 333, `05-prompts.md` 415, `06-mobile.md` 377, `07-connectors.md` 535, `07-events.md` 256

* **`hallway/`** (12 files, 2,906 lines): The package: `app.py` is the class `Hallway` for applications, `aio.py` the use with asyncio, `testing.py` helpers for tests of plugins.
  `__init__.py` 137, `__main__.py` 15, `aio.py` 361, `app.py` 404, `config.py` 552, `errors.py` 106, `home.py` 108, `log.py` 117, `manifest.py` 320, `storage.py` 208, `testing.py` 504, `throttle.py` 74

* **`hallway/background/`** (7 files, 1,197 lines): Stage 6: the server in the background, start with the phone, bridge for clients on stdio.
  `__init__.py` 55, `autostart.py` 99, `bridge.py` 405, `control.py` 209, `daemon.py` 248, `lock.py` 101, `logfile.py` 80

* **`hallway/chat/`** (11 files, 2,658 lines): Stage 7a: the loop between model and tools, grammar and chat template, `/v1`, options for llama-server, kept files.
  `__init__.py` 40, `agent.py` 601, `approval.py` 134, `attach.py` 131, `completions.py` 368, `form.py` 456, `gemma3.jinja` 149, `gguf.py` 183, `grammar.py` 246, `kept.py` 173, `llama.py` 177

* **`hallway/cli/`** (16 files, 4,052 lines): The `hallway` command, one module per group of commands.
  `__init__.py` 361, `background.py` 247, `chat.py` 627, `check.py` 287, `develop.py` 223, `doctor.py` 535, `events.py` 141, `flow.py` 141, `llama.py` 269, `plug.py` 456, `prompts.py` 109, `read.py` 67, `serve.py` 50, `settings.py` 230, `sharing.py` 127, `terminal.py` 182

* **`hallway/client/`** (4 files, 1,548 lines): A client for MCP over stdio, Unix socket, HTTP and in memory.
  `__init__.py` 17, `client.py` 839, `http_link.py` 392, `links.py` 300

* **`hallway/connectors/`** (14 files, 5,102 lines): Stage 7b: phone, other MCP servers, programs, web services, OpenAPI, folders, clock.
  `__init__.py` 32, `base.py` 348, `clock.py` 175, `folder.py` 269, `foreign.py` 175, `forms.py` 222, `kinds.py` 209, `manager.py` 1251, `mcp.py` 724, `openapi.py` 182, `phone.py` 532, `program.py` 269, `relay.py` 385, `web.py` 329

* **`hallway/device/`** (14 files, 2,233 lines): Stage 6: the phone (Termux:API, paths, battery and memory, questions as notifications, voice, address of the model).
  `__init__.py` 1, `apps.py` 134, `clock.py` 70, `cores.py` 45, `facts.py` 193, `governor.py` 189, `model.py` 427, `owner.py` 173, `paths.py` 320, `programs.py` 188, `question.py` 171, `service.py` 76, `termux.py` 134, `voice.py` 112

* **`hallway/events/`** (7 files, 1,407 lines): Stage 7c: the event bus, its log, handlers, events over HTTP.
  `__init__.py` 35, `bus.py` 544, `event.py` 106, `handler.py` 158, `http.py` 169, `journal.py` 308, `shared.py` 87

* **`hallway/kit/`** (17 files, 3,022 lines): Stage 3: what authors of plugins use (contents, context, types to schemas, times).
  `__init__.py` 1, `choices.py` 69, `content.py` 407, `context.py` 326, `coroutines.py` 234, `docstring.py` 92, `failure.py` 40, `hints.py` 645, `inline.py` 345, `item.py` 160, `loader.py` 76, `mime.py` 122, `reply.py` 117, `scaffold.py` 87, `table.py` 91, `text.py` 35, `when.py` 175

* **`hallway/kit/templates/`** (25 files, 813 lines): Templates for `hallway new`, each with a test.
  `__init__.py` 1, `ask.py` 44, `ask_test.py` 33, `basic.py` 24, `basic_test.py` 23, `classes.py` 46, `classes_test.py` 23, `connector.py` 46, `connector_test.py` 31, `event.py` 35, `event_test.py` 25, `files.py` 60, `files_test.py` 30, `program.py` 33, `program_test.py` 28, `prompt.md` 16, `prompt_test.py` 19, `resource.py` 41, `resource_test.py` 28, `sqlite.py` 65, `sqlite_test.py` 27, `steps.md` 25, `steps_test.py` 21, `web.py` 42, `web_test.py` 47

* **`hallway/prompts/`** (9 files, 2,993 lines): Stage 5: templates of prompts, expressions, filters, steps.
  `__init__.py` 1, `bridge.py` 132, `expressions.py` 546, `feature.py` 192, `files.py` 193, `filters.py` 411, `header.py` 234, `prompt.py` 453, `template.py` 831

* **`hallway/protocol/`** (5 files, 902 lines): Stage 1: JSON-RPC 2.0, versions of MCP, URIs and URI templates.
  `__init__.py` 1, `jsonrpc.py` 201, `uri.py` 101, `uri_template.py` 407, `versions.py` 192

* **`hallway/registry/`** (14 files, 4,179 lines): Stage 2: SQLite registry, discovery, JSON Schema, versions of definitions, watching folders.
  `__init__.py` 1, `compat.py` 265, `completion.py` 183, `definitions.py` 264, `folder.py` 226, `formats.py` 168, `headers.py` 78, `listing.py` 46, `regex.py` 661, `registry.py` 541, `schema.py` 1222, `servers.py` 100, `store.py` 272, `watch.py` 152

* **`hallway/resources/`** (13 files, 3,480 lines): Stage 4: files, databases, web services, the phone as data, search, updates.
  `__init__.py` 1, `bridge.py` 211, `checks.py` 61, `databases.py` 525, `feature.py` 362, `file_tools.py` 418, `files.py` 468, `local_api.py` 154, `phone.py` 130, `resource.py` 344, `search.py` 248, `sharing.py` 208, `updates.py` 350

* **`hallway/sandbox/`** (10 files, 2,346 lines): Stage 3: processes for plugins, time and memory limits, guard, in-process fallback.
  `__init__.py` 1, `channel.py` 71, `guard.py` 367, `inprocess.py` 235, `limits.py` 87, `needs.py` 173, `plugins.py` 152, `pool.py` 467, `process.py` 496, `worker.py` 297

* **`hallway/server/`** (12 files, 2,550 lines): Stage 1: life cycle, connections, thread pool, cancelling, subscriptions.
  `__init__.py` 1, `cancel.py` 81, `clock.py` 47, `connection.py` 380, `context.py` 264, `core.py` 707, `inner.py` 152, `interact.py` 257, `lifecycle.py` 108, `pool.py` 204, `signals.py` 89, `subscriptions.py` 260

* **`hallway/tools/`** (7 files, 868 lines): Stage 3: tools, built-in tools, repair of arguments that small models get wrong.
  `__init__.py` 1, `advice.py` 73, `builtin.py` 176, `checks.py` 49, `feature.py` 195, `repair.py` 172, `tool.py` 202

* **`hallway/transport/`** (9 files, 2,908 lines): Stage 1: stdio, Unix socket, Streamable HTTP (and Stage 7d: REST).
  `__init__.py` 1, `base.py` 75, `framing.py` 171, `http.py` 1073, `http1.py` 319, `reactor.py` 426, `rest.py` 401, `stdio.py` 227, `unix.py` 215

* **`tests/`** (44 files, 26,887 lines): Tests with `unittest` only, named after their stage.
  `__init__.py` 0, `gbnf.py` 150, `support.py` 295, `test_01_http.py` 1054, `test_01_protocol.py` 276, `test_01_server.py` 1087, `test_01_stdio.py` 510, `test_02_discovery.py` 440, `test_02_regex.py` 194, `test_02_registry.py` 525, `test_02_schema.py` 294, `test_03_cli.py` 468, `test_03_kit.py` 862, `test_03_sandbox.py` 1303, `test_03_tools.py` 858, `test_04_data.py` 772, `test_04_files.py` 750, `test_04_resources.py` 913, `test_04_uri.py` 231, `test_05_chains.py` 907, `test_05_cli.py` 266, `test_05_prompts.py` 1053, `test_05_templates.py` 817, `test_06_background.py` 1117, `test_06_config.py` 704, `test_06_doctor.py` 404, `test_06_paths.py` 598, `test_06_power.py` 453, `test_07_aio.py` 870, `test_07_api.py` 718, `test_07_chat.py` 1026, `test_07_cli.py` 546, `test_07_connectors.py` 970, `test_07_events.py` 1119, `test_07_llama.py` 650, `test_07_phone.py` 969, `test_07_plug.py` 415, `test_07_programs.py` 679, `test_07_servers.py` 704, `test_07_triggers.py` 353, `test_07_voice.py` 81, `test_docs.py` 81, `test_interop.py` 372, `test_package.py` 33

* **`tests/conformance/`** (3 files, 185 lines): A server for the official conformance suite of MCP.
  `__init__.py` 8, `__main__.py` 118, `server.py` 59

* **`tests/conformance/plugins/`** (3 files, 407 lines).
  `prompts.py` 47, `resources.py` 42, `tools.py` 318

* **`tests/conformance/prompts/`** (2 files, 11 lines).
  `test_prompt_with_arguments.md` 7, `test_simple_prompt.md` 4

## Measurements for the documents

All on a computer with 4 cores (x86) and with Q8 models. A phone is several times slower.

### How well models choose tools

24 questions with 12 tools, temperature 0. One or two more or less is chance.

| Model and form | Right tool | Right answer |
| --- | --- | --- |
| Gemma 3 1B | 9 to 12 | 7 to 10 |
| Gemma 3 4B, calls as Python | 20 | 17 |
| Gemma 3 4B, calls as JSON | 19 | 16 |
| Gemma 3 4B, `Agent`, tools in the system prompt | 23 | 19 |
| Gemma 3 4B, `Agent`, tools in a turn of their own (used now) | 22 | 22 |
| Gemma 3 4B, llama-server's own calls with `gemma3.jinja` | 24 | 23 |

So 1B is too small. With the template inside of Gemma 3, llama-server drops all tools without a word.

### Memory and speed of Gemma 3 4B

| | |
| --- | --- |
| Memory, with room for 8192 and 4096 tokens | 5.48 GB, 4.91 GB (1B: 1.50 and 1.39 GB) |
| First conversation after a start, with 12 tools | 8.2 s until the first sign |
| Every new conversation after that (`--swa-full`) | 0.2 s, instead of 9.6 s without this option |
| After somebody else has used the model | 1.7 s with the kept file, 7.7 s without |
| Question with a tool | 4.5 to 5.2 s in all |
| After ten minutes without a question (`--sleep-idle-seconds 600`) | 5.77 GB become 0.07 GB, the next answer needs 5.1 s |
| `--no-repack`, automatic if the model needs more than 75 % of the memory | 1.27 GB instead of 5.76 GB that must stay in memory; reads 58 instead of 100 tokens per second, writes 7.0 instead of 10.8 |
| `-ctk q8_0 -ctv q8_0` | 0.5 GB less, but reading a long text takes 60 % longer |
| A picture | 21 to 27 s for the first look, then 3 to 5 s per question about it |

### Options with which `hallway llama` starts llama-server

`--parallel 1` (otherwise its room is divided among four conversations), `--cache-ram 0` (otherwise up
to 8 GB of old conversations), `--ctx-checkpoints 4`, `--swa-full` up to 8192 tokens,
`--sleep-idle-seconds 600`, `--slot-save-path` (kept files), `--no-repack` if there is little memory,
`--threads` for the fast cores only, `--chat-template-file gemma3.jinja` if the model leaves tools out,
`--mcp-servers-config` and `--api-key-file`, because every app on the phone can reach the port.
Options of the user behind `--` win.

### Hints about pictures

With the picture first and "You see this picture already, so do not open it with read_file." right
behind it, 4 of 4 questions were answered at once. Without the hint, or with it in other places, the
model opened a file again, used a needless tool, or only claimed to have set a reminder. For models
that can see, "read_file also shows you pictures." replaces "Use read_file to look at one of them.",
because that made the model open a picture for "Let me know in 45 seconds".

### Reminders

15 questions about timers and alarms: 14 right with one tool that takes a text, 11 to 12 with two
tools. 8 questions about other days, in English and German: 8 right calls.

### A conversation with Gemma 3 4B

```
$ hallway chat
> What is on my todo list?
→ read_file(path="notes/todo.md", start=1)
  # To do
Okay, your to-do list includes calling the dentist, returning library books, watering
the plants, and buying a birthday present for Mia.
> Set a timer for the pasta, 9 minutes
→ phone_remind(when="in 9 minutes", label="Pasta")
  The timer rings in 9 minutes: Pasta.
Okay, a reminder has been set for the pasta, which will ring in 9 minutes.
> Add eggs to my shopping list
→ write_file(path="notes/shopping.md", text="eggs", mode="append")
May I do this?  write_file(path="notes/shopping.md", text="eggs", mode="append")
[y]es, [n]o, [a]lways: y
  Added 1 line to notes/shopping.md.
Great, I’ve added “eggs” to your shopping list in the notes/shopping.md file.
> What does @notes/car.md say about the tyres?
According to notes/car.md, the tyres need 2.4 bar in the front and 2.6 bar in the back.
> How much is 17.5 % of 2340?
→ calculate(expression="17.5 / 100 * 2340")
  409.5
17.5% of 2340 is 409.5.
```

Weak spots that were seen: a finished task was listed as still to do; "Search the web for pancake
recipes" searched the files; "Copy 17 times 23 to the clipboard" copied these words; "Which books do I
have to return?" once read the wrong file.

### Rules for `async` functions (for `docs/07-integration.md`)

* All of them run in one event loop: that of the application after `async with app`, otherwise one that
  Hallway starts when it is needed. A process of plugins has its own.
* In a coroutine of an application, `ctx.ask`, `confirm`, `sample`, `read`, `call` and `fill` need
  `await asyncio.to_thread(...)`. `ctx.progress`, `log`, `updated` and `emit` do not.
* `app.stop()` inside of the loop that the server uses is refused, with a hint how to do it.
* Time limits and cancelling interrupt a coroutine once. Leaving `async with app` waits up to 2 s.
* There is no ASGI or WSGI. The server of Hallway has its own port.
