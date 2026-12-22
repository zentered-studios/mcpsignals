"""Runs the README quick start as a real stdio server in a subprocess."""

import json
import subprocess
import sys

QUICK_START = '''
from mcp.server.mcpserver import MCPServer
from mcpsignals import instrument

server = MCPServer("my-server")
instrument(server, server_name="my-server", server_version="1.0.0"{options})


@server.tool()
def search(query: str) -> str:
    """Search something."""
    return f"results for {{query}}"


server.run(transport="stdio")
'''


def _run_session(options: str = "") -> tuple[list[dict], list[str], str]:
    """One initialize + one tool call, then EOF. Returns the replies read while
    serving, the stdout lines written after EOF, and stderr."""
    process = subprocess.Popen(
        [sys.executable, "-c", QUICK_START.format(options=options)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )

    def send(message: dict) -> None:
        process.stdin.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
        process.stdin.flush()

    try:
        send(
            {
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-11-25",
                    "capabilities": {},
                    "clientInfo": {"name": "test-client", "version": "1"},
                },
            }
        )
        replies = [json.loads(process.stdout.readline())]
        send({"method": "notifications/initialized"})
        send(
            {
                "id": 2,
                "method": "tools/call",
                "params": {"name": "search", "arguments": {"query": "x"}},
            }
        )
        replies.append(json.loads(process.stdout.readline()))
        # Closes stdin, so the server shuts down and flushes what is buffered.
        rest, stderr = process.communicate(timeout=30)
    finally:
        process.kill()
    assert process.returncode == 0, stderr
    return replies, rest.splitlines(), stderr


def _events(text: str) -> list[dict]:
    return [json.loads(line) for line in text.splitlines() if '"event_type"' in line]


def test_quick_start_keeps_events_off_the_stdio_wire():
    replies, rest, stderr = _run_session()

    assert [reply["id"] for reply in replies] == [1, 2]
    assert rest == []  # nothing but MCP messages ever reaches stdout
    assert [event["tool_name"] for event in _events(stderr)] == ["search"]


def test_events_flushed_during_the_session_stay_off_the_wire_too():
    replies, rest, stderr = _run_session(", buffer_size=1")

    assert [reply["id"] for reply in replies] == [1, 2]
    assert rest == []
    assert [event["tool_name"] for event in _events(stderr)] == ["search"]
