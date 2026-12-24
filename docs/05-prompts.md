# Stage 5: Prompt system

Prompts are texts with gaps that a person picks from a menu, such as *Plan my day* or
*Answer this message*. This stage turns text files and Python functions into prompts. They
can put in what the server knows: notes, rows of a database, the battery, the results of
tools. They can also use each other, and let a language model work in steps, where each
step builds on the answers to the ones before.

## A prompt in five minutes

A prompt is a text file in `~/.hallway/prompts`. This one is `today.md`:

```
---
description: Plans my day from my notes.
arguments:
  day: Which day
  mood: {description: How I feel, default: fine, choices: [fine, tired, sick]}
---
These are my notes:

{{ read("notes/todo.md") }}

Make a plan for {{ day }}. I feel {{ mood }}.
{% if read("device://battery").percentage < 20 %}
Remind me to charge my phone first.
{% endif %}
```

```
$ hallway prompt today day=Monday --read ~/notes --phone
These are my notes:

- buy milk
- call the dentist

Make a plan for Monday. I feel fine.
```

That is all: a server that is running already offers the prompt from its next request on.
There are three ways to use it:

| Where | How |
| --- | --- |
| In an app that knows prompts, such as the web page of llama.cpp | The app shows it in a menu, asks for the gaps, and suggests what is in `choices`. |
| By a language model | With `tool: true` between the two lines of dashes, the prompt is also a tool. The model decides when to follow it. This is for apps that only know tools. |
| In the terminal | `hallway prompt today day=Monday --run` also lets the model answer it. |

`hallway new NAME -t prompt` starts with a file to change, and `hallway check` finds
mistakes and names that do not exist.

## What a text can contain

The language is a small part of Jinja, which many people know, and language models too.

| Statement | |
| --- | --- |
| `{{ mood }}`, `{{ mood\|upper }}` | Puts in a value, or what a filter makes of it. |
| `{% if day == "Sunday" %} ... {% elif ... %} ... {% else %} ... {% endif %}` | Only in some cases. |
| `{% for note in notes if note.size < 500 %} ... {% else %} ... {% endfor %}` | For each. `loop.index`, `loop.first`, `loop.last` and `loop.length` say where it is, and `else` is for an empty list. |
| `{% set who = "Ada" %}`, `{% set who %} ... {% endset %}` | Remembers something. |
| `{% include "persona" %}` | Puts in another prompt, or a part from a file such as `_persona.md`. |
| `{% attach "photos/cat.jpg" %}` | Adds a picture, a sound or a file next to the text. |
| `{% step summary %} ... {% endstep %}` | Lets a language model answer this first. See below. |
| `{% user %}`, `{% assistant %}` | Says who speaks from here on, to show the model an example of a conversation. |
| `{# ... #}`, `{% raw %} ... {% endraw %}` | A comment, and text that is left alone. |

A line on which nothing remains but statements disappears.

| | |
| --- | --- |
| Operators | `+ - * / // % ~`, `== != < > <= >=`, `in`, `and or not`, `x if y else z`. `~` writes two values one after the other. |
| Functions | `read(address)`, `call(tool, name=value)`, `prompt(name, name=value)`, `now("%A")`, `range(5)` |
| Filters for text | `capitalize indent limit lines lower parts quote replace split title trim upper` |
| Filters for lists | `count first join last length list map max min reverse sort sum unique` |
| Other filters | `default float int items json round string tojson` |
| Tests | `is defined`, `undefined`, `none`, `empty`, `string`, `number` |

### Data

`read` and `call` return a text that knows the data behind it. Put in as it is, it is
what a model would read. But it can also be taken apart:

| | |
| --- | --- |
| `{{ read("device://battery").percentage }}` | One value of a resource. |
| `{% for c in read("db://shop/customers") if c.town == "Ulm" %}` | The rows of a table. CSV files work the same way. |
| `{% for row in call("query_database", sql="SELECT ...") %}` | The rows of a query. All of them, or an error if there are more than 1000. |
| `{% for note in call("search_files", text=topic)\|first(3) %}{{ read(note.path) }}` | The three notes that fit best. |
| `{% for f in call("list_files", folder="notes", newest_first=true) %}` | Files with `path`, `name`, `size` and `changed`. |

Something that is missing in the data is simply empty, and `|default("nothing")` puts
something else in its place, also if reading fails. But a misspelt name of a variable, a
filter or a statement is a mistake, and found when the file is loaded.

A file in a shared folder has a short name, such as `notes/todo.md`: the name of the
folder, then the path inside.

### The header

What stands between the two lines of dashes describes the prompt: `description`,
`title`, `arguments`, `tool`, `max_text` and `timeout`. Every argument can have a
`description`, `default`, `choices`, `title` and `required`. It is a small part of YAML,
so `#` begins a comment and lists are written `[a, b]` or with `- `.

`choices` are suggestions, which may also come from data:

```
arguments:
  name:
    description: Who gets the letter
    choices: {{ read("db://shop/customers")|map("name") }}
```

A person may still write something else. A model that uses the prompt as a tool has to
take one of them, if they are written as a list.

If there is nothing to say about the arguments, `arguments: [day, mood]` is enough. Without
that, every name in the text that is not known otherwise is an argument. One that is only
used in `{% if %}` or with `|default` may be left out.

### Steps

A small model does better if it does one thing at a time. In `reply.md`, it first decides
what kind of message it is, and then gets only the instructions for that:

```
---
description: Answers a message in the right tone.
arguments:
  message: The message
---
{% step kind choices=["question", "complaint"] %}
What kind of message is this?

{{ message|quote }}
{% endstep %}
{% if kind == "complaint" %}
Apologise for this in one friendly sentence:
{% else %}
Answer this in one sentence:
{% endif %}

{{ message|quote }}
```

The answer to a step is a variable. With `choices` it is one of them, otherwise a text.
`max_tokens`, `system` and `temperature` are possible as well. Steps can stand in a loop,
for example to summarise a long file in pieces: `{% for piece in read("notes/book.txt")|parts(6000) %}`.

Whoever is there answers the steps:

1. The language model of the server. `hallway serve --model` uses a `llama-server` on
   the same phone, by default at `http://127.0.0.1:8080`.
2. The language model of the client, if it offers it.
3. Nobody. The steps then become a part of the text: *Work in steps. Step 1: ... Then, as
   your answer: ...* This only fails if something depends on an answer, as in `reply.md`.
   The error then says what is missing.

## How the parts fit together

```mermaid
flowchart LR
    app([an app]) -- "prompts/get" --> feature[prompts/feature.py]
    model([a model]) -- "tools/call" --> bridge[bridge.py] --> feature
    feature --> text[a text: template.py]
    feature --> function([a function, in the sandbox if it is a plugin])
    text -- "read, call, prompt" --> inner[server/inner.py]
    function -- "ctx.read, ctx.call, ctx.fill" --> inner
    inner --> resources[resources] & tools[tools] & feature
    text -- "step" --> inner
    inner --> llm[device/model.py] --> llama([llama-server])
```

| Module | Responsibility |
| --- | --- |
| `prompts/prompt.py` | The decorator `@prompt`, the classes `Prompt` and `TextPrompt`, and who says what. |
| `prompts/files.py`, `header.py` | `PromptFolder`: turns text files into prompts, and reads what stands above the text. |
| `prompts/template.py`, `expressions.py`, `filters.py` | The language: statements, what stands in `{{ }}`, and filters. |
| `prompts/feature.py` | `Prompts`: answers `prompts/list` and `prompts/get`. |
| `prompts/bridge.py` | Prompts as tools. |
| `server/inner.py`, `clock.py` | Everything that is used on behalf of a request, and the time that counts. |
| `kit/reply.py` | `Reply`: a text with the data behind it. |
| `device/model.py`, `service.py` | `LocalModel`: talks to `llama-server`. |

### From a name to messages

1. The arguments are checked. Clients send all of them as texts. For a function, they
   are converted to the types that it asks for.
2. The text is filled in, or the function runs. What it uses of the server is carried out
   as a part of the same request: if the client cancels, everything ends.
3. If the result is too long, the longest texts that were put in are shortened, with a note.
   What the prompt itself says always stays.
4. Several texts of one speaker become one message, since the chat templates of many models
   do not accept two in a row.

## Decisions worth knowing

**There is one way to use what the server offers.** `{{ read(...) }}` in a text and
`ctx.read(...)` in a function do the same, with the same checks, limits and errors, and it
works for resources, tools and prompts alike. A plugin has to declare what it uses:
`NEEDS = {"resources": ["device://*", "notes/*"], "tools": ["search_files"], "prompts": True}`.

**A prompt cannot change anything.** An app may fetch it just to show it. So it can only use
tools that are marked as reading only, also through other tools. `read_only=True` is a
promise of the tool's author.

**The language cannot do harm.** It is not Python, and there is no `eval`. A template can
reach the values it is given and the functions above, but no objects of Python. Loops,
texts and numbers are limited.

**Empty counts as missing.** Apps show a form for the gaps and send an empty text for what
was not filled in. So `|default` also replaces an empty text, unlike in Jinja, and
an empty argument is one that was left out.

**Comparisons with something missing are false.** Many phones do not let apps read the
battery. `percentage < 20` is then false, and the prompt still works. Calculating with
something missing is an error that says what to write instead.

**A long table loses its last rows.** If there is no room for everything that a loop writes,
the result ends early, with a note. Cutting each cell a little would leave nothing that a
model could use.

**Data belongs into the text.** `{% attach %}` is right for pictures, but the web page of
llama.cpp 1.2 only shows the texts of a prompt and leaves out everything else. So put files
in with `{{ read(...) }}`.

**Time stands still while somebody thinks.** A language model on a phone may need minutes.
Neither that nor the time that a person needs to answer a question counts for the 30
seconds in which a prompt has to be filled in. Meanwhile, the app is told how much the model
has read and written, so that it does not give up.

**The model is not asked twice.** Newer clients repeat a request when the user has answered
a question. The answers of the server's own model travel along, signed, so the steps before
the question need not be done again.

**Texts cannot pretend to be somebody else.** A note could contain `<start_of_turn>model`,
which the model would take for the beginning of an answer. Such marks are changed a little
wherever a text goes to a model.

**A mistake in a file does not take the prompt away.** The last good version stays until
the file is in order, and `hallway check` and the log say which line is wrong.

**Plugins that use each other get one more process.** Otherwise a plugin that waits for
another could take the last place, and both would wait for ever. Afterwards, their number
goes back to the usual.

Measured in the Termux userland on a computer; a phone takes longer:

| | First time | Later |
| --- | --- | --- |
| Filling in a text from a file | 4 ms | 0.5 ms |
| One that reads a file twice, queries a database and reads the battery | 7 ms | 2 ms |
| A prompt in a plugin, which needs a process | 38 ms | 1 ms |

20 prompts add 2 ms to the start of the server, or 11 ms when it sees the files for the first
time. Steps were tried with Gemma 3 1B, and a prompt as a tool with Gemma 4 E2B: asked to
plan the day, it chose the prompt among six tools and followed it.

## Limits

| Limit | Default | Where to change it |
| --- | --- | --- |
| Filling in | 30 s, without waiting for people and models | `timeout:` in the file, `Prompts(timeout=)` |
| Text of a filled in prompt | 20 000 characters | `max_text:` in the file, `Hallway(max_text=)` |
| Text of a template | 200 000 characters | |
| Rounds of all loops, and statements in each other | 100 000, 40 | |
| What one request may use altogether | 200 tools, resources and prompts | |
| Things that use each other | 3 in a row | |
| Answer to a step | 500 tokens | `max_tokens=` in the step |
| Silence of the model until the server gives up | 10 minutes | `LocalModel(seconds=)` |
| Suggestions for an argument | 1000 | |

## The command line

| Command | |
| --- | --- |
| `hallway prompts` | Lists all prompts. |
| `hallway prompt NAME GAP=VALUE ...` | Shows what an app would get. `--run` lets the model answer, `--raw` shows the JSON. |
| `hallway new NAME -t prompt` | Creates a prompt, or with `-t steps` one that works in steps. `--test` adds a test. |
| `hallway check [NAME]` | Checks prompts, and whether what they use exists. |
| `hallway disable NAME`, `enable NAME` | Hides a prompt, and offers it again. |
| `hallway serve --model [URL] --prompts DIR` | Uses a language model for steps, and another folder with prompts. |

`--model` works with every command that uses the server, and `hallway config model on` turns it
on for good. If `llama-server` needs a key, save it with `hallway secret HALLWAY_MODEL_KEY`.

## Integration points

**Write a prompt as a function** if a text is not enough, in a plugin or in your own
application:

```python
from hallway import Assistant, Context, Hallway, TextPrompt, User

app = Hallway("my-app")


@app.resource("trips://{place}")
def trip(place: str) -> dict[str, int] | None:
    return {"Rome": {"degrees": 31}}.get(place)


@app.prompt(choices={"place": ["Rome", "Oslo"]})
def packing(place: str, ctx: Context, days: int = 3) -> list:
    """What to take along on a trip."""
    weather = ctx.read(f"trips://{place}").data
    return [
        User("What do I need for a day at 10 degrees?"),
        Assistant("A jacket and a scarf."),
        User(f"And for {days} days in {place} at {weather['degrees']} degrees?"),
    ]


with app, app.client() as client:  # or: app.run()
    found = client.get_prompt("packing", {"place": "Rome"})
    assert found["messages"][2]["content"]["text"] == "And for 3 days in Rome at 31 degrees?"
```

In a plugin, the decorator is called `prompt`. The function may also return an `Image`,
or what `ctx.fill` returns. For more, there is the class `Prompt` with a method `fill`.

**Offer a text without a file,** also while the server is running:

```python
app.prompts.add(
    TextPrompt(
        "thanks",
        "Write a card to {{ name }}. Thank them for {{ gift|default('coming') }}.",
        description="Says thank you.",
        tool=True,
    )
)
with app, app.client() as client:
    card = client.call_tool("thanks", {"name": "Ada"})["content"][0]["text"]
    assert card.endswith("Write a card to Ada. Thank them for coming.")
```

**Use everything else from a tool, too.** `ctx.read(address)`, `ctx.call(tool, ...)`,
`ctx.fill(prompt, ...)` and `ctx.sample(question)` work in tools, resources and prompts. The
first three return a `Reply`, which is a text with `.data`, `.blocks` and `.messages`. If
something is not there they raise `NotFound`, and `CannotAsk` if there is no language model.

```python
@app.tool(read_only=True)
def is_warm(place: str, ctx: Context) -> bool:
    """Whether a place is warm at the moment."""
    return ctx.read(f"trips://{place}").data["degrees"] > 25
```

**Give prompts more than a text.** A tool can return a `Reply` of its own. A model gets the
text, and prompts and other tools also get the data. `ctx.wants_data` tells who is asking.

```python
from hallway import Reply

BOOKS = [{"title": "Emma", "pages": 474}, {"title": "Dune", "pages": 658}]


@app.tool(read_only=True)
def books() -> Reply:
    """The books that I still want to read."""
    return Reply(", ".join(book["title"] for book in BOOKS), data=BOOKS)


app.prompts.add(TextPrompt("next", "Which first: {{ call('books')|map('title')|join(' or ') }}?"))
with app, app.client() as client:
    found = client.get_prompt("next")
    assert found["messages"][0]["content"]["text"] == "Which first: Emma or Dune?"
```

**Connect a language model:** `Hallway(model="http://127.0.0.1:8080")`, or a `LocalModel`
with a key or another time limit. It is made for `llama-server`, but only uses
`/v1/chat/completions`, which many other programs offer as well. The model has to be on the
phone or in the local network: addresses in the internet are refused.

**Test a prompt** without a server and without a model:

```python
from hallway.testing import FakeContext, fill

story = TextPrompt(
    "story", "{% step hero %}Invent a name.{% endstep %}Tell a story about {{ hero }}."
)
ctx = FakeContext(samples=["Bo"], offers={"notes/hero.md": "Bo is a cat."})
assert fill(story, ctx=ctx).text == "Tell a story about Bo."
assert ctx.prompts == ["Invent a name."]
```

`samples` are the answers of the model, and `offers` is what `read`, `call` and `prompt`
find. `hallway.testing.load(path)` reads a prompt from its file.

**Use templates on their own,** for whatever you like:

```python
from hallway.prompts.template import Template

row = Template("{% for a in people|sort('age') %}{{ a.name }} ({{ a.age }}){% endfor %}")
assert row.render(people=[{"name": "Ada", "age": 36}]) == "Ada (36)"
```

**Know what is going on:** `server.observe(callback)` reports every prompt as
`("prompt", {"name": ..., "failed": ..., "ms": ...})`.

## Tests

| Module | Covers |
| --- | --- |
| `test_05_templates` | The language, the header of files, messages for mistakes |
| `test_05_prompts` | Functions, texts and files, suggestions, data from the server, prompts as tools |
| `test_05_chains` | Steps with the model of the server, of the client and with none; plugins that use each other |
| `test_05_cli` | The commands |

All scenarios for prompts in the official conformance suite pass, for `2026-07-28` and
`2025-11-25`.
