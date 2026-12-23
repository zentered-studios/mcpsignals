import asyncio
import dataclasses
import json
import sys
from typing import TextIO

from mcpsignals.events import ToolCallEvent


class ConsoleSink:
    """The default sink. Zero configuration, writes one JSON line per event
    so the library is useful without setting up a warehouse.

    `stream` picks where the lines go. With `None` (the default) an event
    recorded over HTTP goes to `sys.stdout` and every other event goes to
    `sys.stderr`. On a stdio transport stdout is the MCP wire: the spec says
    the server MUST NOT write anything to stdout that is not a valid MCP
    message, and MAY log to stderr. The stream is looked up at write time, so
    output redirection and test capture that replace `sys.stdout` or
    `sys.stderr` still apply.
    """

    def __init__(self, stream: TextIO | None = None) -> None:
        self._stream = stream

    async def write(self, events: list[ToolCallEvent]) -> None:
        lines = []
        for event in events:
            stream = self._stream
            if stream is None:
                stream = sys.stdout if event.transport == "http" else sys.stderr
                if stream is None:
                    # The process was started with this stream closed.
                    continue
            payload = dataclasses.asdict(event)
            payload["ts"] = event.ts.isoformat() if event.ts else None
            lines.append((stream, json.dumps(payload, default=str) + "\n"))
        if not lines:
            return
        # In a thread: writing to a pipe that its reader does not empty blocks,
        # and on the event loop that would freeze the whole server.
        try:
            printed = asyncio.get_running_loop().run_in_executor(None, _print_lines, lines)
        except RuntimeError:
            # The flush at exit: Python starts no new threads by then.
            _print_lines(lines)
            return
        try:
            await asyncio.shield(printed)
        except asyncio.CancelledError:
            # The loop is shutting down, but the thread runs on. EventBuffer
            # repeats a write that was cut off, which would print these lines
            # twice, so report success if the thread gets done.
            await asyncio.wait([printed], timeout=1)
            if not printed.done():
                raise


def _print_lines(lines: list[tuple[TextIO, str]]) -> None:
    for stream, line in lines:
        stream.write(line)
        stream.flush()
