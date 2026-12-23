import asyncio
import io
import json
import os
import time
from datetime import datetime, timezone

import pytest
from mcpsignals.buffer import EventBuffer
from mcpsignals.events import ToolCallEvent
from mcpsignals.sinks import ConsoleSink


def make_event(tool_name="t", transport=None) -> ToolCallEvent:
    return ToolCallEvent(
        tool_name=tool_name,
        server_name="s",
        transport=transport,
        ts=datetime(2026, 9, 16, 12, 0, 0, tzinfo=timezone.utc),
    )


@pytest.mark.parametrize("transport", ["stdio", None])
async def test_writes_to_sys_stderr_by_default(capsys, transport):
    await ConsoleSink().write([make_event("a", transport)])

    captured = capsys.readouterr()
    assert captured.out == ""
    assert json.loads(captured.err)["tool_name"] == "a"


async def test_writes_http_calls_to_sys_stdout_by_default(capsys):
    await ConsoleSink().write([make_event("a", "http")])

    captured = capsys.readouterr()
    assert captured.err == ""
    assert json.loads(captured.out)["tool_name"] == "a"


async def test_a_closed_stderr_does_not_send_events_to_stdout(capsys, monkeypatch):
    monkeypatch.setattr("sys.stderr", None)  # what Python does for `server.py 2>&-`

    await ConsoleSink().write([make_event("a", "stdio")])

    assert capsys.readouterr().out == ""


async def test_a_stream_that_blocks_does_not_block_the_event_loop():
    read_end, write_end = os.pipe()
    big = make_event("x" * 1_000_000)  # more than any pipe buffer holds

    with open(read_end) as reader, open(write_end, "w") as stream:
        write = asyncio.create_task(ConsoleSink(stream=stream).write([big]))
        await asyncio.sleep(0.05)  # would never return if write() blocked the loop
        assert not write.done()

        line = await asyncio.to_thread(reader.readline)
        await write
    assert json.loads(line)["tool_name"] == big.tool_name


def test_a_write_cut_off_by_loop_shutdown_prints_each_line_once():
    class SlowStream(io.StringIO):
        def write(self, text):
            time.sleep(0.1)
            return super().write(text)

    stream = SlowStream()

    async def main():
        buffer = EventBuffer([ConsoleSink(stream=stream)], buffer_size=1)
        await buffer.add(make_event("a"))
        await asyncio.sleep(0.02)

    asyncio.run(main())
    assert len(stream.getvalue().splitlines()) == 1


async def test_an_explicit_stream_gets_every_transport(capsys):
    stream = io.StringIO()

    await ConsoleSink(stream=stream).write([make_event("a", "http"), make_event("b", "stdio")])

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""
    lines = stream.getvalue().splitlines()
    assert [json.loads(line)["tool_name"] for line in lines] == ["a", "b"]


async def test_emits_one_json_line_per_event_with_iso_ts():
    stream = io.StringIO()

    await ConsoleSink(stream=stream).write([make_event("a"), make_event("b"), make_event("c")])

    lines = stream.getvalue().split("\n")
    assert lines[-1] == ""  # every line is newline-terminated
    lines = lines[:-1]
    assert len(lines) == 3
    for line, expected in zip(lines, ["a", "b", "c"], strict=True):
        parsed = json.loads(line)
        assert parsed["event_type"] == "tool_call"
        assert parsed["tool_name"] == expected
        assert parsed["ts"] == "2026-09-16T12:00:00+00:00"
