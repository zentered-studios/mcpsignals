"""Batches events and writes them to every configured sink on a size
threshold or an interval, whichever comes first. A sink failure is caught,
logged at most once per sink instance, and never propagates - a broken sink
must never break the host MCP server.

`add()` only appends to an in-memory queue per sink. Writes run in their own
asyncio tasks, one batch at a time per sink, so a slow sink never delays a
tool call or another sink. Events that arrive during a write wait in the
queue and go out together in the next one. Each queue is bounded: see
`MAX_QUEUE_SIZE`.

A buffer is kept alive only while it holds events: by its interval task,
which ends when it fires, and by the queues in `_undelivered`, which the
`atexit` hook reads. An idle buffer is freed with the server it belongs to.

Pass `flush_interval_s=None` for manual mode: no interval task, nothing
flushed at exit, the caller flushes explicitly (via
`handle_for(server).flush()`).
"""

import asyncio
import atexit
import contextlib
import logging
from collections.abc import Sequence

from mcpsignals.events import Event
from mcpsignals.sinks.base import Sink

logger = logging.getLogger("mcpsignals")

#: Events that may wait per sink while a write is in progress. When the queue
#: is full, new events are dropped and the first drop is logged. Same limit and
#: policy as the Go package. A `buffer_size` above this raises the limit to
#: `buffer_size`, otherwise the size threshold could never be reached.
MAX_QUEUE_SIZE = 1000

#: How long an event loop that is shutting down is held open for the last
#: write. Same as the Go package's default write timeout.
SHUTDOWN_TIMEOUT_S = 10.0

#: asyncio keeps only weak references to tasks. This keeps a running write
#: alive after its buffer is discarded.
_write_tasks: set[asyncio.Task] = set()

#: Queues holding events that must still be written if the process exits now.
#: Queues of manual-mode and stopped buffers are never in here.
_undelivered: set["_SinkQueue"] = set()


def _flush_at_exit() -> None:
    queues = list(_undelivered)
    if not queues:
        return
    for queue in queues:
        queue.requeue_unfinished()

    async def drain_all() -> None:
        await asyncio.gather(*(queue.drain() for queue in queues))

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
            "mcpsignals: %d event write(s) dropped at exit (no event loop available "
            "to flush) - call `await handle_for(server).flush()` explicitly before "
            "shutdown for a guarantee",
            sum(len(queue) for queue in queues),
        )


class _SinkQueue:
    """The events one sink has not stored yet. Each sink has its own queue, so
    a sink that hangs holds back no other."""

    def __init__(self, sink: Sink, buffer_size: int, deliver_at_exit: bool):
        self._sink = sink
        self._buffer_size = buffer_size
        self._max_size = max(MAX_QUEUE_SIZE, buffer_size)
        self._deliver_at_exit = deliver_at_exit
        self._queued: list[Event] = []
        # The batch of every unfinished write. At most one per running event
        # loop, plus those cut off when their loop was closed.
        self._writes: dict[asyncio.Task, list[Event]] = {}
        # The interval fired: write as soon as the current write is done, even
        # below the size threshold.
        self._due = False
        self._warned_failure = False
        self._warned_full = False

    def __len__(self) -> int:
        return len(self._queued)

    def add(self, event: Event) -> None:
        if len(self._queued) >= self._max_size:
            if not self._warned_full:
                self._warned_full = True
                logger.warning(
                    "mcpsignals: queue is full (%d events) for sink %r, dropping new events "
                    "until a write finishes; further drops are not logged",
                    self._max_size,
                    self._sink,
                )
            return
        self._queued.append(event)
        if self._deliver_at_exit:
            _undelivered.add(self)
        self._write_if_needed()

    def write_soon(self) -> None:
        """Write what is queued now, or right after the write in progress."""
        self._due = bool(self._queued)
        self._write_if_needed()

    async def flush(self) -> None:
        earlier = self._current_write()
        if earlier is not None:
            await asyncio.wait([earlier])
        # The events queued before this call are now written, still queued, or
        # in the write that was started in the meantime.
        current = self._current_write()
        if current is None and self._queued:
            current = self._start_write()
        if current is not None:
            await asyncio.wait([current])

    def give_up_exit(self) -> None:
        self._deliver_at_exit = False
        _undelivered.discard(self)

    async def finish(self) -> None:
        """Write what is left while the running loop shuts down."""
        while (current := self._current_write()) is not None:
            await asyncio.wait([current])
            # A write that was cut off drains the queue itself. If the sink
            # used up its time there, it does not get a second round.
            if not current.cancelled() and current.result() is False:
                return
        await self.drain()

    async def drain(self) -> bool:
        """The last write before an event loop or the process goes away.
        Returns False if the sink did not finish in time; its events are then
        queued again."""
        task = asyncio.current_task()
        batch = self._take()
        if not batch:
            self._finished(task)
            return True
        self._writes[task] = batch
        try:
            # gather() for the same reason as in `_write`.
            await asyncio.wait_for(
                asyncio.gather(self._call_sink(batch), return_exceptions=True), SHUTDOWN_TIMEOUT_S
            )
        except asyncio.TimeoutError:
            self._requeue(task)
            logger.warning(
                "mcpsignals: sink %r did not finish within %gs of shutdown",
                self._sink,
                SHUTDOWN_TIMEOUT_S,
            )
            return False
        except asyncio.CancelledError:
            self._requeue(task)
            raise
        self._finished(task)
        return True

    def requeue_unfinished(self) -> None:
        for task in list(self._writes):
            self._requeue(task)

    def _requeue(self, task: asyncio.Task) -> None:
        self._queued[:0] = self._writes.pop(task, [])

    def _take(self) -> list[Event]:
        batch, self._queued = self._queued, []
        self._due = False
        return batch

    def _current_write(self) -> asyncio.Task | None:
        """The write in progress on the running loop, if there is one. Takes
        back the batch of a write that will never finish because its loop is
        closed. A write on another live loop is left alone."""
        loop = asyncio.get_running_loop()
        current = None
        for task in list(self._writes):
            if task.done() or task.get_loop().is_closed():
                self._requeue(task)
            elif task.get_loop() is loop:
                current = task
        return current

    def _write_if_needed(self) -> None:
        if not self._queued or not (self._due or len(self._queued) >= self._buffer_size):
            return
        try:
            if self._current_write() is None:
                self._start_write()
        except RuntimeError:
            # No running asyncio loop: the events stay queued for the flush at exit.
            return

    def _start_write(self) -> asyncio.Task:
        batch = self._take()
        task = asyncio.get_running_loop().create_task(self._write(batch))
        # An eager task factory may already have run the write to its end.
        if not task.done():
            self._writes[task] = batch
            _write_tasks.add(task)
            task.add_done_callback(_write_tasks.discard)
        return task

    async def _write(self, batch: list[Event]) -> bool:
        task = asyncio.current_task()
        call = asyncio.ensure_future(self._call_sink(batch))
        try:
            # Through gather(), a CancelledError that the sink raises by itself
            # is a failed batch like any other. Only a cancel of this task
            # gets out, after the sink call has ended.
            await asyncio.gather(call, return_exceptions=True)
        except asyncio.CancelledError:
            # Nothing in this package cancels a write, so the loop is shutting
            # down: `asyncio.run` cancels every task, then waits for them.
            if call.done() and not call.cancelled():
                self._writes.pop(task, None)  # the sink finished all the same
            else:
                # Written again, because there is no way to tell whether the
                # sink had already stored it.
                self._requeue(task)
            return await self.drain()
        self._finished(task)
        return True

    def _finished(self, task: asyncio.Task) -> None:
        self._writes.pop(task, None)
        if not self._queued and not self._writes:
            _undelivered.discard(self)
        self._write_if_needed()

    async def _call_sink(self, batch: list[Event]) -> None:
        try:
            await self._sink.write(batch)
        except Exception as exc:  # noqa: BLE001 - a sink must never break the host server
            if not self._warned_failure:
                self._warned_failure = True
                logger.error("mcpsignals: sink %r failed, dropping batch: %r", self._sink, exc)


class EventBuffer:
    def __init__(
        self,
        sinks: Sequence[Sink],
        buffer_size: int = 20,
        flush_interval_s: float | None = 5.0,
    ):
        self._queues = [
            _SinkQueue(sink, buffer_size, deliver_at_exit=flush_interval_s is not None)
            for sink in sinks
        ]
        self._flush_interval_s = flush_interval_s
        # One per event loop: a server can be used from several at once.
        self._interval_tasks: dict[asyncio.AbstractEventLoop, asyncio.Task] = {}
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
        task = self._interval_tasks.get(loop)
        if task is None or task.done():
            # A task left behind by a closed loop will never fire.
            for other in list(self._interval_tasks):
                if other.is_closed():
                    self._interval_tasks.pop(other, None)
            self._interval_tasks[loop] = loop.create_task(self._flush_after_interval())

    @property
    def _interval_task(self) -> asyncio.Task | None:
        """The interval task of the running loop, if there is one."""
        return self._interval_tasks.get(asyncio.get_running_loop())

    async def _flush_after_interval(self) -> None:
        try:
            await asyncio.sleep(self._flush_interval_s)  # type: ignore[arg-type]
        except asyncio.CancelledError:
            if self._stopped:
                raise
            # Not cancelled by stop(), so the loop is shutting down (see
            # `_SinkQueue._write`). Deliver here rather than at exit: a sink's
            # connection pool usually works only on the loop that opened it.
            await asyncio.gather(*(queue.finish() for queue in self._queues))
            self._interval_tasks.pop(asyncio.get_running_loop(), None)
            return
        # Does not wait for the writes: with a sink that hangs, every interval
        # would add another waiting task.
        self._interval_tasks.pop(asyncio.get_running_loop(), None)
        for queue in self._queues:
            queue.write_soon()

    async def add(self, event: Event) -> None:
        """Queue `event` for every sink. Never waits for a sink."""
        self._ensure_interval_task()
        for queue in self._queues:
            queue.add(event)

    async def flush(self) -> None:
        """Write everything queued so far and wait until every sink is done
        with it, including a write that was already in progress on this event
        loop. Cancelling `flush()` stops the waiting, not the write.
        """
        await asyncio.gather(*(queue.flush() for queue in self._queues))

    def stop(self) -> None:
        """Cancel the interval tasks (if any are running) and give up the flush
        at exit. Safe to call in manual mode, and safe to call twice.
        Does not flush, and leaves a write in progress untouched: use
        `close()` for a final flush plus stop.
        """
        self._stopped = True
        for loop, task in list(self._interval_tasks.items()):
            # The loop may be running in another thread. If it is closed, the
            # task will never run anyway.
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(task.cancel)
        self._interval_tasks.clear()
        for queue in self._queues:
            queue.give_up_exit()

    async def close(self) -> None:
        """`stop()`, wait for the interval task to settle, then a final
        `flush()`, which also waits for a write in progress. Nothing is left
        running on this loop and no batch is dropped. Idempotent.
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
