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
        for event in events:
            stream = self._stream
            if stream is None:
                stream = sys.stdout if event.transport == "http" else sys.stderr
                if stream is None:
                    # The process was started with this stream closed. print()
                    # would fall back to stdout, the MCP wire.
                    continue
            payload = dataclasses.asdict(event)
            payload["ts"] = event.ts.isoformat() if event.ts else None
            print(json.dumps(payload, default=str), file=stream, flush=True)
