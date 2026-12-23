# mcpsignals (Python)

Drop-in instrumentation for MCP servers. Wrap your server, point it at a
sink, and it records what agents did with your tools into a database you
own - no hosted service, no account.

Requires **Python 3.10 or newer**. Targets the v2 `mcp` SDK (`MCPServer` /
low-level `Server`, `mcp>=2.0.0`).

## Install

```bash
pip install mcpsignals
# with a sink that needs extra dependencies:
pip install "mcpsignals[postgres]"   # or [bigquery], [otlp]
```

## Usage

```python
from mcp.server.mcpserver import MCPServer
from mcpsignals import instrument

server = MCPServer("my-server")
instrument(server, server_name="my-server", server_version="1.0.0")


@server.tool()
def search(query: str) -> str:
    """Search something."""
    return f"results for {query}"
```

Call `instrument()` any time before the server starts handling requests. It
appends to `server.middleware`, and that chain is rebuilt from the live list
on every request, so calling it before or after your `@server.tool()`
definitions makes no difference. The Node.js package differs here: it reads
tool annotations and intent capture from wrapping `registerTool`, so it has
to run before any tool is registered.

With no sink configured it writes JSON lines to the console: to stderr on a
stdio transport, because the MCP spec reserves stdout for protocol messages,
and to stdout over HTTP. Pass `sinks=[ConsoleSink(stream=...)]` to pick one
stream for both. To write to your own database instead:

```python
from mcpsignals import instrument
from mcpsignals.sinks import PostgresSink

instrument(server, server_name="my-server", sinks=[PostgresSink(dsn="postgresql://...")])
```

## Argument capture and redaction

Off by default: no tool arguments are recorded unless you opt in with
`capture_arguments=True`. Even then, by default only argument **keys and
value types** are recorded, never values. See the root README's redaction
section before enabling this in anything handling real user data.

Redaction covers `arguments` only. `error_message` is recorded as is, up to
2000 characters, whether or not `capture_arguments` is on:

- the text of every `isError` result, including the message of a `ToolError`
- the message of an `MCPError`
- on a low-level `Server`, the message of any exception a handler raises
- on `MCPServer` with `mcp` older than 2.4.0, the rejected argument value
  when a call fails argument validation (`input_value='...'`)
- on `MCPServer` with `mcp` older than 2.1.0, the message of any exception a
  tool raises

On newer `mcp` versions `MCPServer` leaves out the argument value, and
records any other exception as `Error executing tool <name>` without its
message. Upgrade to `mcp>=2.4.0`, keep personal data and secrets out of
error messages, or remove them in your own sink before it writes the event.

## Identity: `user_id` and `org_id`

`resolve_identity` is the only thing that ever fills in `user_id` and
`org_id`. Without it both stay `None` on every event.

```python
def resolve_identity(ctx):
    account = look_up_account(ctx)  # your auth layer, not ours
    return (account.id, account.org_id) if account else (None, None)


instrument(server, server_name="my-server", resolve_identity=resolve_identity)
```

It receives the middleware's `ServerRequestContext` and returns a
`(user_id, org_id)` tuple. It may be a plain function or a coroutine;
either is awaited correctly. Returning `(None, None)` records a null
identity, which is what the column means for an anonymous call.

The Node.js package differs here: it passes `{ sessionId }` rather than the
raw context, and returns an object. Porting a resolver between the two means
rewriting both ends. Note that the context Python hands you carries no
session id of its own, for the reason in the limitation below.

It runs **after** your handler settles, so a slow resolver never lands in
`duration_ms` (wall time from call start to response, per
[`schema/events.md`](../../schema/events.md)). A resolver that raises is
logged once and costs you the identity on that event, nothing else: the
event is still recorded, and your handler's result or exception reaches the
client untouched.

## Buffering and flush timing

Events are batched in memory rather than written one per call.
`buffer_size` (default 20) flushes after that many events;
`flush_interval_s` (default 5.0) flushes that many seconds after the first
event. Whichever comes first wins, plus a best-effort flush at exit.

```python
instrument(
    server,
    server_name="my-server",
    sinks=[PostgresSink()],
    buffer_size=100,  # fewer, larger writes
    flush_interval_s=10.0,
)
```

Raising `buffer_size` trades memory and worst-case loss for fewer round
trips: a crash loses whatever is still buffered.

A tool call never waits for a sink. Reaching `buffer_size` starts the write
in the background. Each sink has its own queue and one write at a time;
events recorded meanwhile wait in the queue and go out together in the next
write. A queue holds 1000 events, or `buffer_size` if that is larger. When
it is full, new events are dropped for that sink and the first drop is
logged as a warning on the `mcpsignals` logger. The library sets no timeout
on a sink. One that never returns gets no more events, and `flush()` and
`close()` wait for it: set a timeout inside your own sinks. `PostgresSink`
gives up on a write after 30 seconds.

Because writes run in the background, a test that reads its sink right after
a tool call needs `await handle_for(server).flush()` first.

When the event loop shuts down cleanly (the end of `asyncio.run()` or
`server.run()`), events still buffered are written on that loop, with up to
10 seconds to finish. A write that was in progress is started again, so a
sink that had already stored the batch stores it twice. `BigQuerySink` sends
the same insert ids again, and BigQuery drops the repeated rows on a
best-effort basis.

Events left after that are written from an `atexit` hook on a new event
loop. This is best-effort only: a sink whose connection pool belongs to the
old loop fails there, and the hook logs a warning and drops the events when
it cannot run a loop. Anything that must not be lost should go through an
explicit `await handle_for(server).flush()` before you shut down.

An HTTP server stopped with `SIGTERM` (`docker stop`, a rolling deploy) does
not reach either step: uvicorn ends the process with the signal, before the
loop shuts down and before any `atexit` hook. Close the handle in the
lifespan, which uvicorn does run:

```python
import contextlib

from mcp.server.mcpserver import MCPServer
from mcpsignals import handle_for, instrument


@contextlib.asynccontextmanager
async def lifespan(server):
    try:
        yield {}
    finally:
        await handle_for(server).close()


server = MCPServer("my-server", lifespan=lifespan)
instrument(server, server_name="my-server")
server.run(transport="streamable-http")
```

This works for `streamable-http` only. With `sse` the SDK enters this
lifespan once per client connection, so the first client that leaves would
stop the recording for all others.

When you mount the server into Starlette or FastAPI, or use `sse`, close it
in the host app's lifespan. With streamable HTTP do it after
`session_manager.run()` ends, as in
[`examples/python-starlette`](../../examples/python-starlette/server.py).

`flush_interval_s=None` is manual mode, covered next.

## Request-scoped runtimes and manual flushing

`instrument()` returns the server unchanged. `handle_for(server)` returns an
`InstrumentHandle` with two coroutines: `flush()` delivers everything
buffered so far to every sink and waits for a write already in progress, and
`close()` does a final flush, cancels the interval task, and gives up the
flush at exit. The handle is held in a weak registry keyed by the exact
server object, so it lives as long as the server does; `handle_for()`
returns `None` for a server that never went through `instrument()`.

On a long-lived process the interval task and the flush at exit do the work.
An HTTP server only needs the `close()` in its lifespan shown above. Neither is reliable on a request-scoped host
(a serverless function, or a server built fresh per request): the process
can be frozen or discarded right after the response is sent, and `atexit`
does not correspond to "this invocation is ending".

Pass `flush_interval_s=None` for manual mode. The buffer then skips both the
interval task and the `atexit` hook, so the host owns every flush:

```python
from mcp.server.mcpserver import MCPServer
from mcpsignals import handle_for, instrument


async def handle_request(request):
    server = MCPServer("my-server")
    instrument(
        server,
        server_name="my-server",
        sinks=[...],
        flush_interval_s=None,  # manual mode: the host flushes explicitly
    )

    @server.tool()
    def search(query: str) -> str:
        return f"results for {query}"

    response = await serve(request, server)

    await handle_for(server).flush()  # before returning the response
    return response
```

Call `close()` instead of `flush()` when the server is done for good: at the
end of a test, or when a per-request server is discarded. In the default
interval mode a server discarded without `close()` keeps its buffer in memory
until its last events are flushed, at most `flush_interval_s` plus the write.
Both `flush()` and `close()` are safe to await more than once.

## `session_id`

On a stateful streamable HTTP connection, `session_id` is the
`Mcp-Session-Id` header the client sends with every request after
`initialize`. It wins over a `session_id` the calling agent supplies through
intent capture. On stdio there is no transport session, so `session_id` is
only set when intent capture is enabled and the agent supplies one.

## Full docs

See the [root README](../../README.md) for the redaction model, the sink
comparison, and intent capture, and [`schema/events.md`](../../schema/events.md)
for the event field reference.
