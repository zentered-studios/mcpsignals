import asyncio
import gc
import logging
import subprocess
import sys
import threading
import time
import weakref

import mcpsignals.buffer as buffer_module
import pytest
from mcpsignals.buffer import EventBuffer
from mcpsignals.events import ToolCallEvent


def make_event(tool_name="t") -> ToolCallEvent:
    return ToolCallEvent(tool_name=tool_name, server_name="s")


class RecordingSink:
    def __init__(self):
        self.batches: list[list] = []

    async def write(self, events):
        self.batches.append(list(events))


class FailingSink:
    def __init__(self):
        self.calls = 0

    async def write(self, events):
        self.calls += 1
        raise RuntimeError("sink is down")


class BlockingSink:
    """Every write waits for `release`. Records batches and overlapping writes."""

    def __init__(self):
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.batches: list[list[str]] = []
        self.active = 0
        self.max_active = 0

    async def write(self, events):
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        self.started.set()
        try:
            await self.release.wait()
            self.batches.append([event.tool_name for event in events])
        finally:
            self.active -= 1


def flushes_at_exit(buffer) -> bool:
    return bool(buffer_module._undelivered.intersection(buffer._queues))


async def until(condition):
    """Wait for a background write to make `condition()` true."""
    for _ in range(1000):
        if condition():
            return
        await asyncio.sleep(0.001)
    raise AssertionError("condition not met within 1s")


@pytest.mark.asyncio
async def test_flushes_on_size_threshold():
    sink = RecordingSink()
    buffer = EventBuffer([sink], buffer_size=2, flush_interval_s=999)

    await buffer.add(make_event("a"))
    assert sink.batches == []  # below threshold, not flushed yet
    await buffer.add(make_event("b"))
    await until(lambda: sink.batches)
    assert len(sink.batches) == 1
    assert len(sink.batches[0]) == 2


@pytest.mark.asyncio
async def test_explicit_flush_sends_partial_batch():
    sink = RecordingSink()
    buffer = EventBuffer([sink], buffer_size=100, flush_interval_s=999)

    await buffer.add(make_event("a"))
    await buffer.flush()
    assert len(sink.batches) == 1
    assert len(sink.batches[0]) == 1


@pytest.mark.asyncio
async def test_flushes_on_interval():
    sink = RecordingSink()
    buffer = EventBuffer([sink], buffer_size=100, flush_interval_s=0.05)

    await buffer.add(make_event("a"))
    await until(lambda: sink.batches)
    assert len(sink.batches) == 1


@pytest.mark.asyncio
async def test_sink_failure_is_swallowed_and_does_not_raise():
    sink = FailingSink()
    buffer = EventBuffer([sink], buffer_size=1, flush_interval_s=999)

    # Must not raise, even though the sink always raises.
    await buffer.add(make_event("a"))
    await buffer.flush()
    assert sink.calls == 1


@pytest.mark.asyncio
async def test_one_sink_failing_does_not_block_another():
    good = RecordingSink()
    bad = FailingSink()
    buffer = EventBuffer([bad, good], buffer_size=1, flush_interval_s=999)

    await buffer.add(make_event("a"))
    await buffer.flush()
    assert bad.calls == 1
    assert len(good.batches) == 1


@pytest.mark.asyncio
async def test_manual_mode_starts_no_interval_task_and_registers_no_atexit(monkeypatch):
    registered: list = []
    monkeypatch.setattr(buffer_module.atexit, "register", lambda fn, *a, **k: registered.append(fn))

    sink = RecordingSink()
    buffer = EventBuffer([sink], buffer_size=100, flush_interval_s=None)
    await buffer.add(make_event("a"))

    assert buffer._interval_task is None
    assert registered == []
    assert not flushes_at_exit(buffer)
    assert sink.batches == []  # nothing flushes on its own in manual mode
    await buffer.flush()
    assert len(sink.batches) == 1


@pytest.mark.asyncio
async def test_stop_cancels_the_interval_task_and_leaves_nothing_for_exit():
    buffer = EventBuffer([RecordingSink()], buffer_size=100, flush_interval_s=999)
    await buffer.add(make_event("a"))
    task = buffer._interval_task
    assert task is not None
    assert flushes_at_exit(buffer)

    buffer.stop()
    await asyncio.wait([task])
    assert task.cancelled()
    assert buffer._interval_task is None
    assert not flushes_at_exit(buffer)

    # A later add() must not silently restart the interval task.
    await buffer.add(make_event("b"))
    assert buffer._interval_task is None
    assert not flushes_at_exit(buffer)


@pytest.mark.asyncio
async def test_stop_is_safe_in_manual_mode_and_when_called_twice():
    buffer = EventBuffer([RecordingSink()], buffer_size=100, flush_interval_s=None)
    await buffer.add(make_event("a"))
    buffer.stop()
    buffer.stop()
    assert buffer._interval_task is None


@pytest.mark.asyncio
async def test_close_flushes_then_stops():
    sink = RecordingSink()
    buffer = EventBuffer([sink], buffer_size=100, flush_interval_s=999)
    await buffer.add(make_event("a"))
    task = buffer._interval_task

    await buffer.close()
    assert len(sink.batches) == 1
    assert task is not None and task.cancelled()
    assert buffer._interval_task is None

    await buffer.close()  # idempotent
    assert len(sink.batches) == 1


@pytest.mark.asyncio
async def test_close_waits_for_in_flight_interval_flush():
    sink = BlockingSink()
    buffer = EventBuffer([sink], buffer_size=100, flush_interval_s=0.01)
    await buffer.add(make_event("a"))
    # The interval task has popped the batch and is inside sink.write().
    await asyncio.wait_for(sink.started.wait(), timeout=1)

    close_task = asyncio.create_task(buffer.close())
    await asyncio.sleep(0.05)
    assert not close_task.done()  # close() waits for the in-flight write
    assert sink.active == 1  # and does not cancel it

    sink.release.set()
    await asyncio.wait_for(close_task, timeout=1)
    assert sink.batches == [["a"]]
    assert buffer._interval_task is None


@pytest.mark.asyncio
async def test_cancelling_close_propagates_and_skips_final_flush():
    sink = RecordingSink()
    buffer = EventBuffer([sink], buffer_size=100, flush_interval_s=999)
    await buffer.add(make_event("a"))
    assert buffer._interval_task is not None  # sleeping on the interval

    close_task = asyncio.create_task(buffer.close())
    # One loop iteration: close() has called stop() and is now suspended
    # waiting for the interval task to finish cancelling.
    await asyncio.sleep(0)
    assert not close_task.done()
    close_task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await close_task
    # A cancelled close() must not go on to perform the final flush.
    assert sink.batches == []


@pytest.mark.asyncio
async def test_add_never_waits_for_the_sink():
    sink = BlockingSink()
    buffer = EventBuffer([sink], buffer_size=1, flush_interval_s=None)

    # Would hang here if add() awaited the write: nothing releases the sink yet.
    await asyncio.wait_for(buffer.add(make_event("a")), timeout=1)
    await asyncio.wait_for(sink.started.wait(), timeout=1)
    assert sink.batches == []

    sink.release.set()
    await buffer.flush()
    assert sink.batches == [["a"]]


@pytest.mark.asyncio
async def test_events_added_during_a_write_go_out_in_one_following_write():
    sink = BlockingSink()
    buffer = EventBuffer([sink], buffer_size=2, flush_interval_s=None)
    for name in "ab":
        await buffer.add(make_event(name))
    await asyncio.wait_for(sink.started.wait(), timeout=1)
    for name in "cdefg":
        await buffer.add(make_event(name))

    sink.release.set()
    await until(lambda: len(sink.batches) == 2)  # no flush() needed: threshold is met
    assert sink.batches == [["a", "b"], ["c", "d", "e", "f", "g"]]
    assert sink.max_active == 1


@pytest.mark.asyncio
async def test_full_queue_drops_the_newest_events_and_logs_once(monkeypatch, caplog):
    monkeypatch.setattr(buffer_module, "MAX_QUEUE_SIZE", 3)
    sink = BlockingSink()
    buffer = EventBuffer([sink], buffer_size=1, flush_interval_s=None)
    await buffer.add(make_event("inflight"))
    await asyncio.wait_for(sink.started.wait(), timeout=1)

    with caplog.at_level(logging.WARNING, logger="mcpsignals"):
        for name in "abcde":
            await buffer.add(make_event(name))
    assert len([r for r in caplog.records if "queue is full" in r.getMessage()]) == 1

    sink.release.set()
    await buffer.flush()
    assert sum(sink.batches, []) == ["inflight", "a", "b", "c"]

    await buffer.add(make_event("later"))  # accepts events again once there is room
    await buffer.flush()
    assert sink.batches[-1] == ["later"]


@pytest.mark.asyncio
async def test_a_buffer_size_above_the_queue_limit_is_still_reached(monkeypatch):
    monkeypatch.setattr(buffer_module, "MAX_QUEUE_SIZE", 3)
    sink = RecordingSink()
    buffer = EventBuffer([sink], buffer_size=5, flush_interval_s=None)
    for name in "abcde":
        await buffer.add(make_event(name))
    await until(lambda: sink.batches)
    assert len(sink.batches[0]) == 5


@pytest.mark.asyncio
async def test_flush_waits_for_the_write_in_progress_and_for_its_own_events():
    sink = BlockingSink()
    buffer = EventBuffer([sink], buffer_size=2, flush_interval_s=None)
    for name in "abc":  # "a" and "b" start a write, "c" stays queued
        await buffer.add(make_event(name))
        await asyncio.sleep(0)
    await asyncio.wait_for(sink.started.wait(), timeout=1)

    flushes = [asyncio.create_task(buffer.flush()) for _ in range(2)]
    await asyncio.sleep(0.01)
    assert not any(task.done() for task in flushes)

    sink.release.set()
    await asyncio.wait_for(asyncio.gather(*flushes), timeout=1)
    assert sum(sink.batches, []) == ["a", "b", "c"]


@pytest.mark.asyncio
async def test_cancelling_flush_does_not_abort_the_write():
    sink = BlockingSink()
    buffer = EventBuffer([sink], buffer_size=100, flush_interval_s=None)
    await buffer.add(make_event("a"))
    flush = asyncio.create_task(buffer.flush())
    await asyncio.wait_for(sink.started.wait(), timeout=1)

    flush.cancel()
    with pytest.raises(asyncio.CancelledError):
        await flush
    sink.release.set()
    await until(lambda: sink.batches)
    assert sink.batches == [["a"]]


@pytest.mark.asyncio
async def test_a_slow_sink_does_not_hold_back_or_repeat_on_a_fast_one():
    slow, fast = BlockingSink(), RecordingSink()
    buffer = EventBuffer([slow, fast], buffer_size=1, flush_interval_s=None)
    await buffer.add(make_event("a"))
    await until(lambda: fast.batches)

    slow.release.set()
    await buffer.flush()
    assert slow.batches == [["a"]]
    assert len(fast.batches) == 1


@pytest.mark.asyncio
async def test_a_sink_that_hangs_holds_back_no_other_sink():
    hung, healthy = BlockingSink(), RecordingSink()
    buffer = EventBuffer([hung, healthy], buffer_size=2, flush_interval_s=None)
    for name in "abcdef":
        await buffer.add(make_event(name))
        await asyncio.sleep(0.001)
    await until(lambda: len(healthy.batches) == 3)
    assert hung.batches == []

    hung.release.set()
    await buffer.flush()
    assert sum(hung.batches, []) == list("abcdef")


@pytest.mark.asyncio
async def test_the_interval_adds_no_waiting_tasks_while_a_sink_hangs():
    sink = BlockingSink()
    buffer = EventBuffer([sink], buffer_size=100, flush_interval_s=0.001)
    before = len(asyncio.all_tasks())
    for name in "abcdefghij":
        await buffer.add(make_event(name))
        await asyncio.sleep(0.005)
    # At most the write (two tasks) and one interval task.
    assert len(asyncio.all_tasks()) - before <= 3

    # The interval that fired during the write still counts: no flush() needed.
    sink.release.set()
    await until(lambda: sum(sink.batches, []) == list("abcdefghij"))
    await buffer.close()


@pytest.mark.asyncio
async def test_buffer_size_zero_writes_each_event_once_and_then_idles():
    sink = RecordingSink()
    buffer = EventBuffer([sink], buffer_size=0, flush_interval_s=None)
    before = asyncio.all_tasks()
    await buffer.add(make_event("a"))
    await until(lambda: sink.batches)
    await asyncio.sleep(0.01)
    assert asyncio.all_tasks() == before
    assert len(sink.batches) == 1


def test_event_loops_in_several_threads_store_each_event_once():
    stored: list[str] = []

    class SlowSink:
        async def write(self, events):
            names = [event.tool_name for event in events]
            await asyncio.sleep(0.1)
            stored.extend(names)

    buffer = EventBuffer([SlowSink()], buffer_size=1)

    async def one_request(name):
        await buffer.add(make_event(name))
        await asyncio.sleep(0.3)

    threads = [threading.Thread(target=asyncio.run, args=(one_request(n),)) for n in "abcd"]
    for thread in threads:
        thread.start()
        time.sleep(0.03)  # every write starts while the earlier ones still run
    for thread in threads:
        thread.join()
    assert sorted(stored) == ["a", "b", "c", "d"]


def test_each_event_loop_keeps_one_interval_task():
    buffer = EventBuffer([RecordingSink()], buffer_size=1000, flush_interval_s=999)
    loops = [asyncio.new_event_loop() for _ in range(2)]
    for _ in range(10):  # the loops take turns, both stay open
        for loop in loops:
            loop.run_until_complete(buffer.add(make_event()))
    assert [len(asyncio.all_tasks(loop)) for loop in loops] == [1, 1]

    buffer.stop()
    for loop in loops:
        loop.run_until_complete(asyncio.sleep(0.001))
        assert not asyncio.all_tasks(loop)
        loop.close()


def test_loop_shutdown_gives_a_stuck_sink_one_timeout(monkeypatch):
    monkeypatch.setattr(buffer_module, "SHUTDOWN_TIMEOUT_S", 0.3)
    calls = []

    class StuckSink:
        async def write(self, events):
            calls.append(len(events))
            await asyncio.Event().wait()

    async def main():
        buffer = EventBuffer([StuckSink()], buffer_size=1)
        await buffer.add(make_event("a"))
        await asyncio.sleep(0.01)
        return buffer

    start = time.perf_counter()
    buffer = asyncio.run(main())
    elapsed = time.perf_counter() - start
    assert calls == [1, 1]  # the write that was cut off and one more try
    assert 0.3 <= elapsed < 0.55
    assert flushes_at_exit(buffer)  # still there for the atexit hook
    buffer.stop()


def run_script(body: str, expect_stderr: str = "") -> list[str]:
    """Run `body` in a fresh interpreter, to exercise a real process exit.
    Returns its stdout lines."""
    prelude = """
import asyncio
from mcpsignals.buffer import EventBuffer
from mcpsignals.events import ToolCallEvent

class SlowSink:
    def __init__(self, delay=0.2):
        self.delay = delay
        self.loop = None

    async def write(self, events):
        # Like an asyncpg pool: usable only on the loop that first used it.
        self.loop = self.loop or asyncio.get_running_loop()
        assert self.loop is asyncio.get_running_loop(), "sink used on another loop"
        await asyncio.sleep(self.delay)
        for event in events:
            print(event.tool_name, flush=True)

def event(name):
    return ToolCallEvent(tool_name=name, server_name="s")
"""
    result = subprocess.run(
        [sys.executable, "-c", prelude + body], capture_output=True, text=True, timeout=30
    )
    assert result.returncode == 0, result.stderr
    assert expect_stderr in result.stderr if expect_stderr else result.stderr == ""
    return result.stdout.split()


def test_exit_during_a_write_delivers_the_batch_and_the_queue():
    assert run_script("""
async def main():
    buffer = EventBuffer([SlowSink()], buffer_size=2)
    for name in "abc":
        await buffer.add(event(name))
        await asyncio.sleep(0.01)

asyncio.run(main())
""") == ["a", "b", "c"]


def test_exit_delivers_events_the_interval_had_not_flushed_yet():
    # The buffer is unreachable by then, and the sink only works on its own loop.
    delivered = run_script("""
async def main():
    sink = SlowSink()
    await EventBuffer([sink], buffer_size=1).add(event("a"))
    await asyncio.sleep(0.3)
    for name in "bc":
        await EventBuffer([sink]).add(event(name))

asyncio.run(main())
""")
    assert sorted(delivered) == ["a", "b", "c"]


def test_atexit_delivers_events_left_behind_by_a_loop_that_was_never_shut_down():
    delivered = run_script(
        """
loop = asyncio.new_event_loop()
for name in "abc":
    loop.run_until_complete(EventBuffer([SlowSink()]).add(event(name)))
""",
        expect_stderr="Task was destroyed but it is pending",
    )
    assert sorted(delivered) == ["a", "b", "c"]


@pytest.mark.asyncio
async def test_discarded_buffers_are_released():
    unused = [weakref.ref(EventBuffer([RecordingSink()])) for _ in range(500)]
    gc.collect()
    assert sum(ref() is not None for ref in unused) == 0

    sink = RecordingSink()
    used = []
    for _ in range(500):
        buffer = EventBuffer([sink], flush_interval_s=0.05)
        await buffer.add(make_event())
        used.append(weakref.ref(buffer))
    del buffer
    await until(lambda: len(sink.batches) == 500)  # flushed by the interval, then let go
    await asyncio.sleep(0.05)
    gc.collect()
    assert sum(ref() is not None for ref in used) == 0


def test_a_buffer_keeps_flushing_on_its_interval_across_event_loops():
    sink = RecordingSink()
    buffer = EventBuffer([sink], buffer_size=100, flush_interval_s=0.01)

    async def one_request(name):
        await buffer.add(make_event(name))
        await until(lambda: sink.batches and sink.batches[-1][0].tool_name == name)

    asyncio.run(one_request("a"))
    asyncio.run(one_request("b"))
