# Stage 7: Your own apps

An app that exists already need not know anything about MCP to use the tools on the phone. One
request with a plain address is enough, and most automation apps can send one. An app in Python
can go further and have the whole server inside, so that the model on the phone can use what the
app has.

| Your app | What it uses |
| --- | --- |
| can send requests, such as Tasker, a widget, a web page or a script | [Plain addresses](#plain-addresses), `http://127.0.0.1:8765/api` |
| reads descriptions in the form of OpenAPI | `http://127.0.0.1:8765/openapi.json` |
| is a chat app for servers with the protocol of OpenAI | [`/v1`](07-chat.md#in-other-chat-apps), a model that has the tools already |
| speaks MCP | `http://127.0.0.1:8765/mcp`, or the program [`hallway connect`](06-mobile.md) |
| can only start programs | `hallway call`, `hallway emit`, `hallway chat` |
| wants to know what happens | [Events](07-events.md) |
| is written in Python | [Hallway inside of it](#inside-a-python-program) |
| has something that the model should use | A [connector](07-connectors.md): for a program, a web service, or another MCP server |

## Plain addresses

`hallway start` lets apps connect, and `hallway token` shows the password that they need:

```
$ hallway start
$ curl -H "Authorization: Bearer $(hallway token)" localhost:8765/api/tools/add_line \
    -d '{"path": "notes/shopping.md", "text": "eggs"}'
{"text":"Added \"eggs\" to notes/shopping.md."}
```

| Address | |
| --- | --- |
| `GET /api/tools`, `GET /api/tools/NAME` | Which tools there are, with a JSON Schema of their arguments |
| `POST /api/tools/NAME` | Uses one. The body has the arguments, as JSON or as a form |
| `GET /api/resources` | Which [resources](04-resources.md) there are |
| `GET /api/read?uri=notes/todo.md` | The content of one, by its name or its address. The answer is the file itself, not JSON |
| `GET /api/prompts`, `POST /api/prompts/NAME` | The [prompts](05-prompts.md), and one that is filled in |
| `POST /api/events/NAME`, `GET /api/events` | Sends [events](07-events.md), and waits for some |
| `GET /openapi.json` | All tools as an OpenAPI 3.1 document |

The answer of a tool has its `text`, and `data` if the tool has structured data. Anything else,
such as a picture, is in `content`, in the form of MCP. If something does not work, the status
says so, and there is a text for people:

```
$ curl -H "Authorization: Bearer $(hallway token)" localhost:8765/api/tools/add_line \
    -d '{"path": "notes/shopping.md"}'
{"error":{"message":"The arguments for add_line are not right:\n- missing required property \"text\""}}
```

| Status | |
| --- | --- |
| 401 | The password is missing or wrong |
| 404 | There is no such tool, prompt, resource or address |
| 422 | The tool has failed, or was given the wrong arguments. The text is what a model would read |
| 503 | There is too much to do. Try again later |

A tool ends when the app hangs up. If it needs an answer of the user, a notification asks for
it. A request like this *is* a call of the tool: nobody asks whether it may be done, as with a
chat. So only give the password to apps that you trust.

**A web page on the phone** can do the same, if it was loaded from the phone itself, such as
from `http://localhost:9000`. Pages from the internet are refused:

```js
async function use(tool, values) {
    const answer = await fetch(`http://127.0.0.1:8765/api/tools/${tool}`, {
        method: "POST",
        headers: {Authorization: `Bearer ${localStorage.password}`},
        body: JSON.stringify(values),
    });
    const found = await answer.json();
    if (!answer.ok) throw new Error(found.error.message);
    return found.text;
}
```

**Without the password,** `hallway config background.password off` lets in every app on the
phone. Requests with a body then have to say `Content-Type: application/json`, because otherwise
any web page could send one.

## Inside a Python program

```python
import threading

from hallway import Hallway

app = Hallway("garden", "2.1", description="What grows in my garden")
beds = {"north": "beans", "south": "tomatoes"}
lock = threading.Lock()


@app.tool
def plant(bed: str, what: str) -> str:
    """Writes down what was planted in a bed."""
    with lock:
        beds[bed] = what
    app.resources.updated("garden://beds")
    return f"There are {what} in the {bed} bed now."


@app.resource("garden://beds")
def show() -> dict[str, str]:
    """Which plants are in which bed."""
    return beds


app.http(8766, token="garden-password")

with app:  # it runs until the end of this block
    ...  # your window, your bot, or whatever the program does
```

The functions are an ordinary part of the program and can use all it has. With `app.http`, other
apps can use them, too. The server of the phone is one of those apps, so the model gets the
tool:

```
$ hallway secret GARDEN_PASSWORD
$ hallway plug garden http://127.0.0.1:8766/mcp 'headers.Authorization=Bearer $GARDEN_PASSWORD'
Plugged in: garden (garden 2.1)
  garden_plant  Writes down what was planted in a bed.
  1 resource
$ hallway call garden_plant bed=north what=onions
There are onions in the north bed now.
```

| | |
| --- | --- |
| `app.start()`, `app.stop()` | The same as `with app:`, for programs with a beginning and an end elsewhere. An app that was stopped cannot be started again; make a new one. |
| `app.run()` | For a program that is nothing but a server |
| `app.client()` | A client in the same process, to use the tools yourself |
| `app.tools.add(function)`, `app.tools.remove("plant")` | Also while it runs. Clients learn about it at once. |
| `app.share`, `app.connectors`, `app.events`, `app.prompts` | Everything that the other documents describe |
| `Hallway("garden", home="~/.garden")` | With a folder for plugins, prompts and settings. Without one, nothing is stored. |
| `Hallway.from_home()` | What the user has set up for the phone, as the `hallway` command serves it |
| `background.client()` | Uses the [server in the background](06-mobile.md#integration-points), and has none of its own |

**Functions run on threads of the server,** so that a window does not freeze while one works.
Two tools can run at the same time (`Hallway(limits=Limits(heavy_threads=4))` allows more).
Protect what several of them change with a lock, as above. And most toolkits want their windows
to be changed only on the main thread. Each has a function for that, such as `mainthread` in
Kivy.

## With asyncio

Bots, web applications and many modern apps have an event loop. With `async with`, the server
starts without blocking it, and `async` functions run *in* it. So they can use the same
sessions, databases and locks as the rest of the application:

```python
import asyncio

from hallway import Context, Hallway

app = Hallway("kitchen")
stove = asyncio.Lock()


@app.tool
async def cook(dish: str, ctx: Context) -> str:
    """Cooks something. There is only one stove."""
    async with stove:
        for minute in range(1, 4):
            ctx.progress(minute, 3, f"cooking {dish}")
            await asyncio.sleep(0.01)
    return f"The {dish} is ready."


async def main() -> None:
    async with app, app.client() as client:
        answers = await asyncio.gather(
            client.call_tool("cook", {"dish": "soup"}),
            client.call_tool("cook", {"dish": "rice"}, on_progress=print),
        )
        for answer in answers:
            print(answer["content"][0]["text"])


asyncio.run(main())
```

In this case, `app.client()` has the same methods as elsewhere, but they are awaited. This also
goes for a client of another server, such as `background.client()` or `Client.http(…)`:

```python
from hallway import Client


async def watch(client: Client) -> None:
    async with client as server, server.listen(tools=True, resources=True) as changes:
        async for method, params in changes:
            print(method, params)
```

If a task is cancelled, so is its request. The functions that a client gets, such as
`on_elicit`, run in the loop, and may be `async`.

**A function must not hold up the loop.** Whatever needs an answer of somebody else does, so
`ctx.ask`, `ctx.confirm`, `ctx.sample`, `ctx.read`, `ctx.call` and `ctx.fill` raise an error in
an `async` function that says what to write instead:

```python
@app.tool(destructive=True)
async def clean_up(ctx: Context) -> str:
    """Throws away what is left in the kitchen."""
    if not await asyncio.to_thread(ctx.confirm, "Throw everything away?"):
        raise ToolError("Nothing was thrown away.")
    return "The kitchen is empty."
```

`ctx.progress`, `ctx.log`, `ctx.updated` and `ctx.emit` can be used directly. A
[plugin](03-tools.md) has its own process with its own loop. There, all of them can be used
directly.

**A program without a loop** can have `async` functions as well. Hallway then starts a loop in a
thread of its own, once the first one is called. All of them share it, also those of
[connectors](07-connectors.md).

**If a framework has functions for the beginning and the end** instead of one place for
`async with`, this keeps it open in between:

```python
import contextlib

open_things = contextlib.AsyncExitStack()


async def on_startup() -> None:
    await open_things.enter_async_context(Hallway("shop"))


async def on_shutdown() -> None:
    await open_things.aclose()
```

## How the parts fit together

```mermaid
flowchart LR
    plain([Tasker, widgets, web pages]) -- "/api" --> rest[RestApi]
    chat([chat apps]) -- "/v1" --> completions[ChatApi]
    mcp([MCP clients]) -- "/mcp" --> transport[HttpTransport]
    rest --> transport
    completions --> transport
    transport --> server[Server]
    inside([your program]) -- "with app, async with app" --> server
    server -- on its threads --> functions[your functions]
    server -- in your event loop --> coroutines[your async functions]
```

| Module | Responsibility |
| --- | --- |
| `app.py` | `Hallway`: all parts together, for a program and for the command line. |
| `transport/rest.py` | `/api` and `/openapi.json`. Each request becomes one of MCP. |
| `events/http.py`, `chat/completions.py` | What stands behind `/api/events` and `/v1`. |
| `kit/coroutines.py` | Runs `async` functions in the loop of the application, or in one of its own. |
| `aio.py` | `async with app`, and `AsyncClient`. |

## Decisions worth knowing

**Plain addresses are a thin layer.** Behind them is the same request of MCP that any other
client sends. So the arguments are repaired in the same way, the same limits count, and
`hallway logs` shows the call like all others.

**The server stays outside of the event loop.** It answers from its own threads, also while the
application is busy. And whoever has no `async` functions pays nothing: importing `asyncio`
takes 50 ms and 10 MB on a phone, so this happens only when it is needed.

**There is one loop for all.** A connection that was opened in one loop does not work in
another. If every call had a loop of its own, no two calls could share a session.

**It is not an ASGI or WSGI application.** Web frameworks could run it inside of theirs then,
but that is made for large servers. Here, it has its own port next to them, which works with
every framework, and streams, limits and passwords are the same everywhere.

**Errors are errors.** A tool that fails is a normal answer in MCP, with a mark. Automation apps
only look at the status, so here it is 422, and the text for the model stands in
`error.message`.

## Limits

* An app in an APK, or on an iPhone, may not be able to start other processes. Plugins then run
  in threads of the app, with [weaker protection](03-tools.md). This has not been tried on such
  a device.
* `asyncio` only. Trio and others work with `with app:` and the functions with `def`.
* An `async` function occupies one of the server's threads until it is done, although it does
  nothing there. So the limit for tools at the same time counts for them, too.
* Whoever has the password can use every tool. There are no users with different rights.
* The examples were tried with `curl` and in Chromium, not with Tasker or other automation apps.

## Integration points

This document is about nothing else. See also the same section in the documents about
[tools](03-tools.md#integration-points), [resources](04-resources.md#integration-points),
[prompts](05-prompts.md#integration-points), [events](07-events.md#integration-points),
[connectors](07-connectors.md#integration-points) and the [chat](07-chat.md#integration-points),
and [Foundation](01-foundation.md#integration-points) for new transports and features.

**More addresses for your app:** a transport passes every path below `/shop` to your function,
after it has checked the password. It runs on the thread of the network, so it must not take
long:

```python
from hallway.transport.rest import reply


def price(exchange) -> None:
    reply(exchange, {"tea": 3.5})


shop = Hallway("shop")
transport = shop.http(8767, token="shop-password")
transport.routes["/shop"] = price
```

A request may have 4 MB. `transport.rooms["/shop"] = 32 * 1024 * 1024` allows more, for those
who have the password.

## Tests

`test_07_api` covers the addresses, passwords, web pages, OpenAPI (also that what goes in and
comes out fits its schemas) and `/v1`. The addresses for events are in `test_07_events`.
`test_07_aio` covers `async` functions in applications, connectors, plugins and clients,
cancelling, time limits and the end of the loop. That `asyncio` is only imported if somebody needs
it is a part of `test_01_stdio`.
