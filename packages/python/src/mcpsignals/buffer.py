"""Batches events and writes them to every configured sink on a size
threshold or an interval, whichever comes first. A sink failure is caught,
logged at most once per sink instance, and never propagates - a broken sink
must never break the host MCP server.

`add()` only appends to an in-memory queue. Sink writes run in their own
asyncio task, one batch at a time, so a slow sink never delays a tool call.
Events that arrive during a write wait in the queue and go out together in
the next one. The queue is bounded: see `MAX_QUEUE_SIZE`.

A buffer is kept alive only while it holds events: by its interval task,
which ends after one flush, and by `_undelivered`, which the `atexit` hook
reads. An idle buffer is freed with the server it belongs to.

Pass `flush_interval_s=None` for manual mode: no interval task, nothing
flushed at exit, the caller flushes explicitly (via
`handle_for(server).flush()`).
"""

import asyncio
import atexit
import logging
from collections.abc import Sequence

from mcpsignals.events import Event
from mcpsignals.sinks.base import Sink

logger = logging.getLogger("mcpsignals")

#: Events that may wait while a sink write is in progress. When the queue is
#: full, new events are dropped and the first drop is logged. Same limit and
#: policy as the Go package. A `buffer_size` above this raises the limit to
#: `buffer_size`, otherwise the size threshold could never be reached.
MAX_QUEUE_SIZE = 1000

#: How long an event loop that is shutting down is held open for the last
#: write. Same as the Go package's default write timeout.
SHUTDOWN_TIMEOUT_S = 10.0

#: asyncio keeps only weak references to tasks. This keeps a running write
#: alive after its buffer is discarded.
_write_tasks: set[asyncio.Task] = set()

#: Buffers holding events that must still be written if the process exits now.
#: Manual-mode and stopped buffers are never in here.
_undelivered: set["EventBuffer"] = set()


def _flush_at_exit() -> None:
    buffers = list(_undelivered)
    if not buffers:
        return

    async def drain_all() -> None:
        await asyncio.gather(*(buffer._drain() for buffer in buffers))

    # Best-effort only: the loop the sinks were used on is gone, and there is
    # no guarantee a new one can run at interpreter shutdown. Callers that
    # need a guaranteed flush should `await handle_for(server).flush()` (or
    # `.close()`) explicitly before shutting down.
    drain = drain_all()
    try:
        asyncio.run(drain)
    except RuntimeError:
        drain.close()
        logger.warning(
            "mcpsignals: %d buffered event(s) dropped at exit (no event loop available "
            "to flush) - call `await handle_for(server).flush()` explicitly before "
            "shutdown for a guarantee",
            sum(buffer._undelivered_count() for buffer in buffers),
        )


class EventBuffer:
    def __init__(
        self,
        sinks: Sequence[Sink],
        buffer_size: int = 20,
        flush_interval_s: float | None = 5.0,
    ):
        self._sinks = list(sinks)
        self._buffer_size = buffer_size
        self._max_queue_size = max(MAX_QUEUE_SIZE, buffer_size)
        self._flush_interval_s = flush_interval_s
        self._events: list[Event] = []
        # Per sink: events taken off the queue that the sink has not finished
        # writing. Non-empty only during a write, or after one was cut off by
        # its event loop shutting down.
        self._unwritten: list[list[Event]] = [[] for _ in self._sinks]
        self._write_task: asyncio.Task | None = None
        self._warned_sinks: set[int] = set()
        self._warned_full = False
        self._interval_task: asyncio.Task | None = None
        # Manual mode (`flush_interval_s=None`) never starts the interval task
        # and never flushes at exit. `stop()` flips this too, so a later
        # `add()` cannot silently restart the task.
        self._stopped = flush_interval_s is None
        if flush_interval_s is not None:
            # One hook for all buffers. Registering it again moves it to the
            # end: exit hooks run last-in first-out, so it runs before any
            # hook the host registered earlier, such as closing a sink's pool.
            atexit.unregister(_flush_at_exit)
            atexit.register(_flush_at_exit)

    def _ensure_interval_task(self) -> None:
        # Started by an event, from inside a running event loop - constructing
        # EventBuffer itself must not require a loop to exist yet.
        if self._stopped:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = self._interval_task
        # A task left behind by an earlier loop will never fire.
        if task is None or task.done() or task.get_loop() is not loop:
            self._interval_task = loop.create_task(self._flush_after_interval())

    async def _flush_after_interval(self) -> None:
        try:
            await asyncio.sleep(self._flush_interval_s)  # type: ignore[arg-type]
        except asyncio.CancelledError:
            if self._stopped:
                raise
            # Not cancelled by stop(), so the loop is shutting down (see
            # `_write`). Deliver here rather than at exit: a sink's connection
            # pool usually works only on the loop that opened it.
            current = self._current_write()
            if current is not None:
                await asyncio.wait([current])
            if self._undelivered_count():
                await self._drain()
            return
        # Cleared first, so an event added during the flush starts a new one.
        self._interval_task = None
        await self.flush()

    async def add(self, event: Event) -> None:
        """Queue `event`. Never waits for a sink."""
        self._ensure_interval_task()
        if len(self._events) >= self._max_queue_size:
            if not self._warned_full:
                self._warned_full = True
                logger.warning(
                    "mcpsignals: queue is full (%d events), dropping new events until a sink "
                    "write finishes; further drops are not logged",
                    self._max_queue_size,
                )
            return
        self._events.append(event)
        if not self._stopped:
            _undelivered.add(self)
        self._write_if_threshold_reached()

    async def flush(self) -> None:
        """Write everything queued so far and wait until every sink is done
        with it, including a write that was already in progress. Cancelling
        `flush()` stops the waiting, not the write.
        """
        earlier = self._current_write()
        if earlier is not None:
            await asyncio.wait([earlier])
        # The events queued before this call are now written, still queued, or
        # in the write that another caller started in the meantime.
        current = self._current_write()
        if current is None and self._undelivered_count():
            current = self._start_write()
        if current is not None:
            await asyncio.wait([current])

    def stop(self) -> None:
        """Cancel the interval task (if one is running) and give up the flush
        at exit. Safe to call in manual mode, and safe to call twice.
        Does not flush, and leaves a write in progress untouched: use
        `close()` for a final flush plus stop.
        """
        self._stopped = True
        if self._interval_task is not None:
            self._interval_task.cancel()
            self._interval_task = None
        _undelivered.discard(self)

    async def close(self) -> None:
        """`stop()`, wait for the interval task to settle, then a final
        `flush()`, which also waits for a write in progress. Nothing is left
        running on the loop and no batch is dropped. Idempotent.
        """
        task = self._interval_task
        self.stop()
        if task is not None:
            # Not `suppress(CancelledError)` around `await task`: a
            # cancellation aimed at close() itself surfaces at that same await
            # and would be swallowed too. gather(return_exceptions=True) hands
            # the interval task's own CancelledError back as a value while a
            # cancel of close() still raises out of the await. (3.10-safe:
            # `Task.cancelling()` is 3.11+.)
            await asyncio.gather(task, return_exceptions=True)
        await self.flush()

    def _undelivered_count(self) -> int:
        return len(self._events) + max(map(len, self._unwritten), default=0)

    def _current_write(self) -> asyncio.Task | None:
        """The write in progress on the running loop, if there is one. A write
        left behind by a loop that is gone will never finish, so it does not
        count; its events are still in `_unwritten`."""
        task = self._write_task
        if task is None or task.done() or task.get_loop() is not asyncio.get_running_loop():
            return None
        return task

    def _write_if_threshold_reached(self) -> None:
        if len(self._events) < self._buffer_size:
            return
        try:
            if self._current_write() is None:
                self._start_write()
        except RuntimeError:
            # No running asyncio loop: the events stay queued for the flush at exit.
            return

    def _start_write(self) -> asyncio.Task:
        task = asyncio.get_running_loop().create_task(self._write())
        # An eager task factory may already have run the write to its end, and
        # that may have started the next one.
        if not task.done():
            self._write_task = task
            _write_tasks.add(task)
            task.add_done_callback(_write_tasks.discard)
        return task

    async def _write(self) -> None:
        try:
            await self._write_queued()
        except asyncio.CancelledError:
            # Nothing in this package cancels a write, so the loop is shutting
            # down: `asyncio.run` cancels every task, then waits for them.
            await self._drain()
            return
        self._write_task = None
        self._write_if_threshold_reached()

    async def _drain(self) -> None:
        """The last write before an event loop or the process goes away. A
        batch whose write was cut off is written again, because there is no
        way to tell whether the sink had already stored it."""
        try:
            await asyncio.wait_for(self._write_queued(), SHUTDOWN_TIMEOUT_S)
        except asyncio.TimeoutError:
            logger.warning(
                "mcpsignals: a sink did not finish within %gs of shutdown", SHUTDOWN_TIMEOUT_S
            )

    async def _write_queued(self) -> None:
        batch, self._events = self._events, []
        for unwritten in self._unwritten:
            unwritten.extend(batch)
        # Each _write_to_sink swallows and logs its own failure, so nothing
        # here needs to inspect the results.
        await asyncio.gather(
            *(self._write_to_sink(index) for index in range(len(self._sinks))),
            return_exceptions=True,
        )
        # Not reached when this write is cancelled. Reached with events left
        # only when a sink raised CancelledError by itself: that batch is
        # dropped like any other failed one.
        self._unwritten = [[] for _ in self._sinks]
        if not self._events:
            _undelivered.discard(self)

    async def _write_to_sink(self, index: int) -> None:
        sink, batch = self._sinks[index], self._unwritten[index]
        if not batch:
            return
        try:
            await sink.write(batch)
        except Exception as exc:  # noqa: BLE001 - a sink must never break the host server
            sink_id = id(sink)
            if sink_id not in self._warned_sinks:
                self._warned_sinks.add(sink_id)
                logger.error("mcpsignals: sink %r failed, dropping batch: %s", sink, exc)
        self._unwritten[index] = []
