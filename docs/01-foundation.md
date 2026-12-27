# Stage 1: Foundation

Messages, transports and the server's life cycle. Everything later stages add
(tools, resources, prompts) plugs into what is described here.

## What it does

* Speaks MCP `2026-07-28`, which has no sessions, and the four older versions
  `2025-11-25`, `2025-06-18`, `2025-03-26` and `2024-11-05`, which start with an
  `initialize` handshake. llama.cpp uses `2024-11-05` when it launches a server.
* Offers three transports. They can run at the same time in one process.

  | Transport | For | Access control |
  | --- | --- | --- |
  | stdio | a host that launches the server, such as llama.cpp | the host owns the process |
  | Unix socket | other programs in Termux | file permissions and the peer's user id |
  | Streamable HTTP | web apps, other apps on the phone | bearer token, `Host` and `Origin` checks |

* Starts, stops and restarts cleanly. Clients stay connected during a restart.

The old "HTTP+SSE" transport with two endpoints is not included. The
specification replaced it in 2025 with Streamable HTTP, which still streams with
server-sent events (SSE).

## How the parts fit together

```mermaid
flowchart TB
    subgraph transport
        stdio[stdio.py] --- framing[framing.py]
        unix[unix.py] --- reactor[reactor.py]
        http[http.py] --- http1[http1.py]
        http --- reactor
        unix --- framing
    end
    subgraph server
        connection[connection.py] --> core[core.py]
        core --> pool[pool.py]
        pool --> handler([handler])
        handler --> context[context.py]
        core --> hub[subscriptions.py]
    end
    stdio --> connection
    unix --> connection
    http --> connection
    context -- "Sink.send" --> transport
```

| Module | Responsibility |
| --- | --- |
| `protocol/jsonrpc.py` | Decode, check and encode JSON-RPC 2.0. Pure functions. |
| `protocol/versions.py` | Protocol versions, request metadata, log levels. |
| `transport/framing.py` | `LineSplitter` (bytes to messages), `Outbox` (messages to a possibly slow client). |
| `transport/reactor.py` | One thread that watches all sockets and timers. |
| `transport/stdio.py`, `unix.py`, `http.py`, `http1.py` | The transports. |
| `server/connection.py` | One client: which protocol era applies, which requests are running. |
| `server/context.py` | One request: progress, logs, questions to the client, the final answer. |
| `server/interact.py` | Asking the user or the client's model, in both protocol eras. |
| `server/subscriptions.py` | Who wants to hear about which changes. |
| `server/pool.py`, `lifecycle.py`, `signals.py`, `core.py` | Threads, states, signals, and the `Server` that ties them together. |
| `client/` | A synchronous client for all transports and versions. |

### The path of a request

1. A transport receives bytes and passes one message to its `Connection`.
2. The connection decides the era. Requests with modern metadata are served by
   the modern rules, everything after an `initialize` by the legacy rules. Both
   can be mixed on one connection.
3. `Server.dispatch` runs the handler inline (tiny work), in the *light* lane
   (listing, reading) or in the *heavy* lane (tool calls, two at a time). A third
   lane is for [events](07-events.md), so that they never keep a client waiting.
4. The handler returns a dictionary or raises `RpcError`. `RequestContext` makes
   sure that exactly one final answer is sent, and nothing after it.

## Decisions worth knowing

**Threads, not asyncio.** Importing `asyncio` takes about 50 ms and 10 MB on
Termux. The server uses lazy threads that exit after 15 idle seconds, and one
reactor thread that all sockets share. An idle server only has blocked threads and
does not wake the processor at all. For the same reason the core avoids `logging`,
`http.server`, `dataclasses` and other expensive modules; a test guards this. Your
own functions can be `async` nevertheless: see [Your own apps](07-integration.md#with-asyncio).

Measured in the Termux userland (Python 3.14, x86-64 container), median of 15:

| Process | First answer | Memory |
| --- | --- | --- |
| Bare Python reading one line | 17 ms | 10.3 MB |
| Server on stdio | 37 ms | 12.9 MB |
| Server on stdio, HTTP and a Unix socket | 44 ms | 13.7 MB |

**A stray `print` cannot break the protocol.** The stdio transport moves the real
stdout to a private descriptor and points descriptor 1 at stderr. That also
covers child processes. Call `claim_standard_streams()` first thing in your
program to include modules that print while they are imported.

**HTTP needs a token.** Any app on the phone can reach a port on `127.0.0.1`, and
so can web pages. Without a token the constructor refuses, unless you pass
`allow_anonymous=True`. `Host` is checked against DNS rebinding, `Origin` against
foreign websites, and only `application/json` bodies are accepted, because
browsers do not send those across sites without asking first.

**Slow clients cost little memory.** Responses are never dropped, but progress and
log messages are when a client falls behind, and repeated change notifications
are merged. A tool that reports its progress in a tight loop is slowed down to ten
messages per second; short bursts and the final message always arrive.

**Questions to the user need no memory.** In the modern protocol a tool that needs
input returns `input_required`, and the client repeats the call with the answers.
What was answered so far travels in `requestState`, which is signed and bound to
the client, the method, the parameters and an expiry time.

## Limits

All in `Limits`, passed to `Server(limits=...)`:

| Limit | Default | Meaning |
| --- | --- | --- |
| `max_message_bytes` | 4 MiB | Largest message from a client |
| `max_in_flight` | 64 | Unfinished requests per connection |
| `max_queue` | 64 | Requests waiting per lane; beyond that the answer is "busy" |
| `light_threads`, `heavy_threads` | 2, 2 | Concurrency |
| `drain_seconds` | 5 | How long a stop waits for running requests |
| `client_reply_seconds` | 300 | How long a legacy client may take to answer a question |
| `input_ttl` | 900 | How long `requestState` stays valid |

JSON may be nested 100 levels deep. HTTP connections, sessions and timeouts are
arguments of `HttpTransport`.

## States

```mermaid
stateDiagram-v2
    [*] --> created
    created --> starting: start()
    starting --> running
    starting --> failed: a part did not start
    running --> draining: stop() or restart()
    draining --> stopped: stop()
    draining --> starting: restart()
    stopped --> starting: start()
    failed --> starting: start()
```

* **start** starts features in order, then transports. If one fails, the others
  are stopped again and the error is raised.
* **stop** stops accepting, ends subscriptions, waits for running requests,
  cancels the rest, then stops everything in reverse order.
* **restart** restarts the features while transports stay open. Requests that
  arrive meanwhile wait and are answered afterwards.
* `Server.run()` adds signals: SIGTERM and Ctrl+C stop, a second one exits at
  once, and SIGHUP restarts if `reload_on_hangup=True`. With `on_signal`, a program
  decides itself what a signal means.

## Integration points

**Run a server** as the main program:

```python
import sys
from hallway import Server
from hallway.transport.stdio import StdioTransport

server = Server("my-server", "1.0")
server.add_transport(StdioTransport())
sys.exit(server.run())
```

**Embed it** in an application: call `server.start()` and `server.stop()` instead.
`server.add_transport(transport, required=False)` lets it start even if this
transport cannot, for example because its port is taken.
`server.observe(callback)` reports state changes and finished requests,
`server.status()` returns a snapshot.

**Add a feature.** Tools, resources and prompts are features too:

```python
import time
from hallway.server.core import Feature


class Clock(Feature):
    name = "clock"

    def install(self, server):
        server.method("clock/now", self.now)

    def capabilities(self, era):
        return {"experimental": {"clock": {}}}

    def now(self, ctx, params):
        ctx.progress(1, 1, "looked at the clock")
        return {"time": time.time()}


server.mount(Clock())
```

**Announce changes** with `server.hub`: `offer("tools")` once at start, then
`list_changed("tools")` or `resource_updated(uri)`. The hub works out which
clients want to know, in both eras. `on_interest(callback)` tells a feature when
somebody starts or stops listening, so that it only watches for changes when it
has to.

**Write a transport** by implementing `start(server)`, `stop_accepting()` and
`stop()`, creating a `Connection` per client, and passing messages to
`connection.receive(data, sink)`. The `Sink` carries answers back and must never
block. `transport/unix.py` is a compact example.

**Use the client**:

```python
from hallway.client import Client

with Client.unix("~/server.sock") as client:  # or .stdio([...]), .http(url, token=...)
    result = client.request("clock/now", on_progress=print)
```

It prefers the modern protocol, falls back to `initialize`, answers the server's
questions through `on_elicit`, `on_url`, `on_sample` and `roots`, and raises `ClientError`
for every kind of connection problem and `RpcError` for errors the server reports. If a
server of version `2025-11-25` ends a stream early, the client asks for the rest of it.

## Tests

```
python -m unittest                          # everything
python -m unittest tests.test_01_stdio      # one module
```

| Module | Covers |
| --- | --- |
| `test_01_protocol` | JSON-RPC, hostile input, versions, framing |
| `test_01_server` | Cancellation, thread pool, life cycle, both eras, subscriptions, input requests |
| `test_01_stdio` | Real processes, signals, stray output, Unix sockets, running out of descriptors |
| `test_01_http` | Parser, status codes, header checks, access control, SSE, legacy sessions |
