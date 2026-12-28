# Stage 7: Chat with a model on the phone

llama.cpp runs a language model on the phone, and Hallway has the tools. `hallway chat` brings
them together: it tells the model what there is, carries out what the model asks for, shows it
the results, and asks you before anything is changed. The same model and the same tools can be
used in the browser, in other chat apps and in scripts. Nothing leaves the phone.

## Five minutes

In Termux:

```
pkg install llama-cpp
llama download -hf ggml-org/gemma-4-E2B-it-GGUF:Q4_0
hallway llama
```

The download has 3.4 GB. `hallway llama` finds the model, starts llama.cpp in a way that suits a
phone, and stays until you press Ctrl+C:

```
gemma-4-E2B-it-Q4_0.gguf is ready, with room for 8192 tokens.
  In a terminal:  hallway chat
  In a browser:   http://127.0.0.1:8080
                  It asks for this key once: 958af441…
Ctrl+C ends it.
```

Then share something, such as a folder with notes, in a second session of Termux (swipe from the
left edge of the screen, *New session*):

```
hallway share --write notes=documents:Notes
hallway plug phone tools=flashlight,remind,notify
hallway start
hallway chat
```

This is a real conversation. The lines with an arrow show what the model does, and the ones
below what it gets back:

```
gemma-4-E2B-it-Q4_0.gguf with 11 tools. /help shows more.
> What is on my todo list?
→ read_file(path="notes/todo.md")
  # To do
Your to-do list is:
• [ ] call the dentist about Thursday
• [ ] return the library books
• [x] water the plants
• [ ] buy a birthday present for Mia
> Set a timer for the pasta, 9 minutes
→ phone_remind(label="pasta", when="in 9 minutes")
  The timer rings in 9 minutes: pasta.
I've set a timer for the pasta in 9 minutes.
> Add eggs to my shopping list
→ add_line(path="notes/shopping.md", text="eggs")
May I do this? [y]es, [n]o, [a]lways: y
  Added "eggs" to notes/shopping.md.
I've added eggs to your shopping list.
> What does @notes/car.md say about the tyres?
The tyres for your car need 2.4 bar in the front and 2.6 bar in the back, with the next
inspection scheduled for March 2027.
> How much is 17.5 % of 2340?
→ calculate(expression="17.5% of 2340")
  409.5
17.5% of 2340 is 409.5.
```

[Resource system](04-resources.md) is about files and other data,
[Connectors](07-connectors.md#the-phone) about what the phone can do. Fewer tools are better for
a small model: it finds the right one more often, and has less to read.

## Which model

| Model | File | Memory with room for 8192 or 4096 tokens | Questions right, of 36 | Changes right, of 34 | Writes |
| --- | --- | --- | --- | --- | --- |
| **Gemma 4 E2B**, Q4_0 | 2.8 GB | 2.0 or 1.9 GB | 33 | 30 | 27 tokens per second |
| Gemma 4 E2B, Q8_0 | 5.0 GB | 2.9 or 2.8 GB | 34 | 31 | 19 |
| Gemma 3 4B, Q8_0 | 4.1 GB | 5.5 or 4.9 GB | 33 | 31 | 12 |
| Gemma 3 4B, Q4_K_M | 2.5 GB | 3.8 or 3.3 GB | 30 | 27 | 10 |
| Gemma 3 1B, Q8_0 | 1.1 GB | 1.5 or 1.4 GB | 11 | 2 | 40 |

The questions are about notes, appointments, a database, the phone and calculations, and some
need no tool at all. An answer counts as right if both the tool and the text are. The changes
are requests such as *I have bought the milk. Remove it from the list.* The speed is that of a
computer with four cores, to compare the models. **A phone is several times slower.**

There is no Gemma with 3 billion parameters, so nothing here is called *3B*. Gemma 3 4B and
Gemma 4 E2B are the closest.

**Gemma 4 E2B is the best choice for most phones.** Half of its file is a table of which it
needs one row for each word. That half stays in the file, and Android can have its memory back
at any time. The 1B model is quick, but it seldom finds the right tool, and invents answers.

Any other model that llama.cpp can run will do. `hallway llama` finds files that end with
`.gguf` in the current folder, `~/models`, the home folder, the folders of llama.cpp and Hugging
Face, and in the downloads and documents of the phone. If there are several, it shows them, and
a part of the name is enough: `hallway llama 4b`. The next time it takes the same one without
being told.

**If the phone has little memory,** it warns you, makes the room smaller and leaves the weights
in the file. This can be done by hand as well:

| | |
| --- | --- |
| `hallway llama --context 4096` | The model can remember half as much. With Gemma 3 4B, that saves 0.6 GB. |
| `hallway llama -- --no-repack` | The weights stay in the file, so that Android can take their memory back and read them again. Gemma 3 4B then has 1.3 GB that must stay instead of 5.8 GB. It reads 58 instead of 100 tokens per second and writes 7 instead of 11. |
| `hallway llama -- -ctk q8_0 -ctv q8_0` | Saves 0.5 GB with Gemma 3 4B, but it reads long texts at about 60 % of the speed. |

**The model leaves the memory after ten minutes without a question.** The next question brings
it back, which took 2 to 5 seconds on the computer. `hallway llama -- --sleep-idle-seconds -1`
keeps it there.

**Thinking is off.** Gemma 4 can think before it answers, but then even a greeting takes five
times as long. `/think` in a chat lets it do so for a while, and
`hallway config model_thinks on` for good.

## In the terminal

| | |
| --- | --- |
| `@notes/todo.md` | Puts a file into the question: one that is shared, or any other by its path. The Tab key completes the name, and `@"my list.md"` is for names with spaces. |
| `/tools` | What the model can use |
| `/files TEXT` | Which files there are, or only those with this in their name |
| `/clear` | Forgets what was said |
| `/think`, `/voice` | Let it think, or speak. The same again ends it. |
| `/translate good morning` | Any [prompt](05-prompts.md) works like this, too. With several arguments: `/plan day=Monday tasks=…` |
| `/exit`, or Ctrl+D | Ends the chat |
| Ctrl+C | Stops an answer |

**Before a tool changes something, it asks.** *Always* is remembered for this tool. A question
of the tool itself, such as *Which of the two lists?*, appears here as well.

**Speaking:** `hallway chat --voice` listens with the speech recognition of the phone and reads
the answers aloud. This needs the app Termux:API and `pkg install termux-api`. What happens to
the recording is up to the phone: many send it to Google or to their manufacturer, unless the
language was downloaded for use without a connection.

## Pictures

`llama download` also gets a second file, with which the model can see. `hallway llama` uses it
if you ask for it, since it needs up to 1.3 GB more memory:

```
$ hallway llama --pictures
$ hallway chat "What is the name of the dog on @notes/IMG_2026.jpg, and which number should I call?"
The name of the dog is Bruno, and you should call 0171 555 0199.
$ hallway chat "Look at the picture card.jpg in my notes and remind me of the appointment"
I see from the picture that your next dental appointment is on Tuesday, January 12 at 10:30. I
have set a reminder for that.
```

So the model can also look at pictures itself if they are in a shared folder. Gemma 4 E2B needed
5 seconds for a photo on the computer, Gemma 3 4B 20 seconds. Later questions about the same
picture are quick.

Gemma 4 can look more or less closely. With at most 280 tokens for a picture, which is the usual
value here, it answered 13 of 14 questions about a receipt, a letter, a screenshot and other
pictures. `hallway llama --pictures -- --image-max-tokens 560` makes it 14, but takes almost
three times as long.

## In the browser

llama.cpp has a page of its own at `http://127.0.0.1:8080`, and the tools are there, too.

* At the first time it says *Access denied*. Tap *Enter API Key*, and enter the key that
  `hallway llama` has shown. The browser remembers it. Without it, every app and every web page
  on the phone could use your tools.
* The menu for files and tools shows *hallway* with the number of tools that are on.
* The page asks before every tool, also before those that only read.
* It knows tools, but no prompts and no resources. And it cannot show the question of a tool.
  That becomes a notification instead.
* `hallway llama` gives it a system message that says where the notes of the user are. Without
  that, a small model asks you for details instead of looking. The browser takes this text at
  its first visit and keeps it. After that, you can change it in the settings of the page.
* The page has some tools of its own, for example one that searches old conversations. Small
  models confuse them with those for your files. The system message and the template for Gemma 3
  put ours first. Of 16 questions about notes, Gemma 4 E2B and Gemma 3 4B then began 13 with the
  right tool. Without all this, it was 2 and 3.

So for a small model, `hallway chat` is still the better choice: it shows the model nothing but
your own tools and the names of your files, and it reads without asking.

## In other chat apps

Many apps can use a server with the protocol of OpenAI. Give them the address
`http://127.0.0.1:8765/v1` and the password that `hallway token` shows, after `hallway start`.
The app sees one model, and does not need to know that there are tools:

```
$ curl -H "Authorization: Bearer $(hallway token)" localhost:8765/v1/chat/completions \
    -d '{"messages": [{"role": "user", "content": "What do I have to buy?"}]}'
{"id":"chatcmpl-…","model":"gemma-4-E2B-it-Q4_0.gguf","object":"chat.completion","choices":[{
"message":{"role":"assistant","content":"You have milk, bread, tomatoes, and coffee on your
shopping list.","reasoning_content":"read_file(path=\"notes/shopping.md\")\n"},…
```

* What the model does along the way arrives as `reasoning_content`, which most apps show as its
  thoughts.
* Nobody can ask you in such an app. So a tool that would change something asks with a
  notification, and waits for up to 90 seconds. `hallway config chat.allow add_line,change_line`
  allows it for good.
* A system message of the app takes the place of `chat.system`.
* An app that brings `tools` of its own can use them together with ours. It then gets their
  calls, as from any other model. With `"tool_choice": "none"` or a `response_format`, it gets
  the bare model.
* The model works for one after the other. Up to four may wait.

## In scripts

Only the answer goes to the standard output, and everything else to the standard error:

```
$ hallway chat "What do I have to buy?"
You have milk, bread, tomatoes, and coffee on your shopping list.
$ cat notes/todo.md | hallway chat "Which of these are done?"
The only task that is done is "water the plants".
```

If another program is slow, write a `-` at the end: `slow | hallway chat "What is new?" -`.
Without it, the chat goes on after three seconds.

A script in `~/.shortcuts/tasks` is a button on the home screen, with the app Termux:Widget.
This one listens to a question and reads the answer aloud:

```
#!/data/data/com.termux/files/usr/bin/sh
exec hallway chat --voice --once
```

## What the model may do

It can use every tool of the server, or only some with
`hallway chat --only read_file,calculate`.

| Tools | |
| --- | --- |
| that only read, such as `read_file` | are free to use |
| that change something harmless, such as a flashlight | as well |
| that write, delete, or reach other people | need your permission: in the terminal, or as a notification |
| that ask you themselves, such as `phone_sms` | are not asked about twice |

`chat.allow` has the tools that need no permission any more. If nobody can be asked, nothing
happens, and the answer says how to allow it:

```
This has to be allowed first, with: hallway config chat.allow add_line
```

## How the parts fit together

```mermaid
flowchart LR
    terminal([hallway chat]) --> agent[Agent]
    apps([Other chat apps]) -- "/v1" --> agent
    agent -- "question, tools, results" --> llama[llama-server]
    agent -- calls --> server[Hallway server]
    browser([Browser]) --> llama
    llama -- "calls, through hallway connect" --> server
    files[("HOME/llama/*.kept")] -. "what it has read" .-> llama
```

| Module | Responsibility |
| --- | --- |
| `chat/agent.py` | `Agent`: the loop between the model and the tools, what the model hears besides the question, and what fits into its memory. |
| `chat/form.py` | How tools, calls and results are written, for models that were trained for tools and for others. |
| `chat/grammar.py` | From the schemas of the tools to a grammar for llama.cpp. |
| `chat/gemma3.jinja` | The same form as a template, for the page of llama.cpp. |
| `chat/kept.py` | What the model has read about the tools, kept in a file. |
| `chat/gguf.py` | Finds models and reads what they say about themselves. |
| `chat/llama.py` | With which options llama-server suits a phone. |
| `chat/approval.py` | Who decides whether something may be changed. |
| `chat/attach.py` | Files and pictures in a question. |
| `chat/completions.py` | `/v1` for other apps. |
| `device/model.py` | `LocalModel`: speaks with llama-server, or others with the same protocol. |
| `device/voice.py`, `device/question.py` | Speaking and listening, and questions as notifications. |
| `cli/llama.py`, `cli/chat.py`, `cli/flow.py` | The two commands, and text on a small screen while it is still being written. |

## How `hallway llama` starts it

llama-server is made for computers. `hallway llama --print` shows what is different here:

| Option | Why |
| --- | --- |
| `--parallel 1` | Otherwise four conversations share the room, and each has a quarter of it. |
| `--ctx-size` | 8192 tokens, or less if the phone has little memory. A dozen tools need an eighth of it. |
| `--ctx-checkpoints 4 --cache-ram 0` | Otherwise up to 8 GB of old conversations stay in memory. |
| `--swa-full` | See [below](#decisions-worth-knowing). |
| `--slot-save-path` | A folder for the files with what the model has read. |
| `--sleep-idle-seconds 600` | It leaves the memory if nobody needs it. |
| `--threads` | Only the fast cores. If the slow ones help, the fast ones wait for them. |
| `--chat-template-file` | Only for Gemma 3 and its relatives. Their own template says nothing about tools, and llama-server then drops them without a word. |
| `--reasoning off` | No thinking, unless `model_thinks` is on. |
| `--no-repack` | Only if there is little memory. |
| `--mmproj`, `--image-max-tokens` | Only with `--pictures`. |
| `--mcp-servers-config`, `--api-key-file` | The tools for the page in the browser, and its key. `--no-tools` does without both. |
| `--ui-config` | The system message of the page. It contains `chat.system` and `instructions`. |

Whatever comes after `--` is passed on and wins. Options that the installed version does not
have are left out. What ends this command, such as Ctrl+C or closing the terminal, also ends
llama-server, which would otherwise keep its memory. `HOME/llama/server.log` has what it said.

## Decisions worth knowing

**The loop is here, and not in llama.cpp.** Its page in the browser has one, too. But that runs
only while the page is open, asks before every tool, and gives the model nothing but tools and a
text that never changes. With a loop of its own, Hallway can name the files that exist, limit
what a tool returns, and say what small models need to hear.

**A grammar instead of repairs.** Gemma 3 was not trained for tools. While it writes a call,
llama.cpp only allows names and arguments that exist, with values of the right type. So there
are no damaged calls. Models with a form of their own, such as Gemma 4, use that.

**Tools look like Python, and calls are JSON.** A tool as a Python function takes half the room
of its schema, and models have seen millions of them. JSON can hold any value.

**What is always the same comes first.** Every conversation begins with the same turn about the
tools. The model has read it already, so a new conversation starts at once. The answers became
better as well: 22 instead of 19 out of 24, compared to tools in the system prompt.

**Remembering needs the whole window.** In most of its layers, Gemma 3 only looks at the last
1024 tokens, and llama-server forgets the others. Then every new conversation reads all the
tools again: 9.6 seconds on the computer, and a minute or more on a phone. With `--swa-full` it
is 0.2 seconds.

**What was read is kept in a file.** After a restart, or when somebody else has used the model
in between, it need not read the tools again. With Gemma 3 4B, such a file has 100 MB. There are
at most two, and only if reading took longer than five seconds.

**Every word of the rules was measured.** These four are what the model is told besides the
tools:

> * Small talk, general knowledge such as history or cooking, translations, ideas and texts such
>   as an email: answer directly, without a tool.
> * Questions about the user, such as appointments, plans, lists, notes and data, about the
>   phone, the current time or a calculation: use the tool that fits. You have access to all of
>   this, so never guess.
> * If you do not know in which file something is, look for it with a tool. Do not ask the user
>   for a path.
> * After the result has arrived, answer the question with it in one or two sentences.

Without them, Gemma 4 E2B used a tool for all of 12 questions that need none, and looked for
*Romeo and Juliet* in the notes. With them, it answers 8 or 9 of them right. Without the words
*directly, without a tool*, Gemma 3 4B used a tool for 9 of the 12. Now it has 11 right. Without
the examples in the second rule, E2B says that it has no access to your appointments.

**A failure is something that the user says.** Small models like to claim that all went well,
even if the tool has failed: 3 of 5 times with E2B. No mark in the result has changed that. A
sentence of the user right behind it does: *add_line has failed. Read what it says, and correct
it, or use another tool. …* Since then, neither E2B nor Gemma 3 4B has made a false claim in 8
such cases. And if you say no, or nobody can be asked, the answer does not come from the model
at all. It would have been *I have added bananas to your shopping list* in two of five cases.

**Half a call is no call.** If an answer becomes too long in the middle of a call, nothing
happens, and you get to know that. The same call a second time is not carried out either, and
after eight rounds the model has to answer with what it has.

**Results are short.** What a tool returns, or a file in a question, may fill 30 % of the room.
The tool knows this limit, and can say how to get the rest. If a conversation becomes too long,
the model forgets the oldest questions, and half of all at once, so that it need not read
everything again each time.

## Limits

* **Small models make mistakes.** They take the wrong file now and then, do only the first of
  two things (*Take bread and coffee off my list*), or say that they have done something without
  doing it. The lines with an arrow show what really happened. Clear names of files help most.
* E2B says that a reminder is set, also if the calendar still waits for you to save it. The
  calendar is open in front of you at that moment.
* It looks for the words of the question. If the notes are in English, ask in English.
* Nobody could try this on a real phone yet. The commands ran with the llama-server of Termux on
  a computer. How fast a model is, how warm the phone gets and when Android ends llama-server
  depends on the phone. [Mobile adaptation](06-mobile.md) says how to keep programs running.
* `/v1` was tested with the requests that such apps send, but not with the apps.

## The command line

| Command | |
| --- | --- |
| `hallway llama [MODEL]` | Starts llama.cpp. `--pictures` lets it see, `--context` says how much it can remember, `--port` where it is, and `--chat` begins a chat at once. `--print` only shows the command. |
| `hallway chat` | A conversation in the terminal |
| `hallway chat QUESTION` | One question, for scripts |
| `hallway chat --voice` | Speaking and listening. `--once` ends it after one question. |

`--system TEXT`, `--only TOOLS` and `--model URL` are for one chat, and so are `--read`,
`--write` and the other options with which you can [share](04-resources.md) something. Without
those, the chat uses the server in the background, if there is one. After an update of Hallway,
`hallway restart` gives that server the new version.

| Setting | Usually | |
| --- | --- | --- |
| `chat.system` | | Who the model is, such as *You are a friendly pirate* |
| `chat.allow` | none | Tools that it may use without asking, although they change something. `on` stands for all. |
| `ask_by_notification` | on | Whether the question of a tool becomes a notification, if the app in use cannot show it |
| `model`, `model_key` | off | Where the model is, if not at `http://127.0.0.1:8080`, and its password. Turn it on for [prompts with steps](05-prompts.md) and tools that ask the model. |
| `model_thinks` | off | Whether it may think before it answers |

## Integration points

**In a Python program,** `Agent` needs a model and a client. The client can be that of an
application, of the [server in the background](06-mobile.md), or of any other MCP server:

```python
from hallway import Hallway
from hallway.chat import Agent, Kept

app = Hallway.from_home()
model = app.language_model()

with app, app.client() as client:
    agent = Agent(model, client, kept=Kept(model, app.home.llama))
    print(agent.ask("What does my car need?"))
```

`agent.run` shows what happens while it does, which a window can show as well:

```python
with Hallway.from_home() as app, app.client() as client:
    agent = Agent(model, client, system="You are a friendly pirate.", only=["read_file"])
    for step in agent.run([{"role": "user", "content": "What is on my todo list?"}]):
        if step.kind == "text":
            print(step.text, end="", flush=True)
        elif step.kind == "call":
            print("→", step.call)
        elif step.kind == "result":
            print("  failed" if step.failed else "  done")
```

Whoever does not want the rest calls `close()`, for example with `contextlib.closing`. Then the
model stops at once, and so does a tool. From another thread, a `CancelToken` of
`hallway.server.cancel` does the same: `agent.run(messages, cancel=token)`.

**Who may change something** is for `agent.confirm` to decide. It gets the call and the tool,
and returns whether that is allowed, or a text that says why not. Without it, everything is:

```python
def confirm(call, tool):
    return input(f"{call}? ") == "y"


agent.confirm = confirm
```

**Another model,** such as one on a computer in the same network, needs a server with the
protocol of OpenAI: `hallway chat --model http://192.168.1.5:8080`, or the setting `model`. With
other servers than llama-server there is no grammar, and nothing is kept in files.

**An application of your own** offers `/v1` to other apps as soon as it has `app.http()`. See
[Your own apps](07-integration.md).

## Tests

`test_07_chat` covers the loop, the grammar (with a reader for such grammars, so that every rule
is tried), the forms, and that the template says the same as the code. `test_07_llama` is about
models, options, starting and ending, and the kept files, `test_07_cli` about the terminal, also
in a real pseudo terminal, `test_07_voice` about speaking, and `test_07_api` about `/v1` and
permissions. A pretended model answers in all of them. The numbers in this document come from
real ones.
