"""Answer runs that live on the server, independent of the browser connection.

An answer used to be produced inside the HTTP response: when the lawyer switched to another
chat the browser closed the connection, the generator was cancelled, and the answer was lost.
Now the answer runs as a background task that records every event; any number of
connections can follow it, from the start, and the result is saved whether or not anyone is
watching. One run per chat at a time.

A run that answers with a question attached to a persisted row (an answer_runs row, created
by the API layer) also keeps its progress in the database: the text written so far, the step
and source events, and the status. The progress is flushed at most every FLUSH_S seconds,
always at step boundaries, and immediately when the run ends; the API replays it after a
restart, so neither the question nor the partial answer is lost (chat/run_state.py). State
still in process memory is the fast path; several API workers would coordinate through the
rows (each has a unique id and an owner).
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import AsyncIterator, Callable, Coroutine
from dataclasses import dataclass, field
from typing import Any

import httpx

from legal_api import llm
from legal_api.chat import run_state

logger = logging.getLogger(__name__)

KEEP_FINISHED_S = 600       # a finished run can still be replayed from memory this long
FLUSH_S = 2.0               # persisted progress is refreshed at most this often
PUMP_TICK_S = 0.25          # how often a run checks whether a flush is due


@dataclass
class Run:
    chat_id: uuid.UUID
    run_id: uuid.UUID | None = None   # the persisted answer_runs row, if any
    events: list[tuple[str, dict]] = field(default_factory=list)
    summary: list[tuple[str, dict]] = field(default_factory=list)  # non-delta events, for replay
    text: str = ""                    # the answer text written so far (deltas accumulate)
    steps: dict[str, dict] = field(default_factory=dict)   # latest state of each step
    phase: str | None = None          # the step that was last active
    done: bool = False
    cancelled: bool = False
    user_cancelled: bool = False   # the lawyer asked to stop (the only way a run is cut short)
    finished_at: float | None = None
    task: asyncio.Task | None = None
    pump: asyncio.Task | None = None
    _changed: asyncio.Event = field(default_factory=asyncio.Event)
    _dirty: bool = False
    _urgent: bool = False
    _last_flush: float = 0.0

    def emit(self, event_type: str, data: dict) -> None:
        self.events.append((event_type, data))
        if self.run_id is not None:
            if event_type == "delta":
                self.text += str(data.get("text", ""))
            else:
                self.summary.append((event_type, data))
                if event_type == "step":
                    self.steps[data["name"]] = data
                    if data["state"] == "active":
                        self.phase = data["name"]
                    self._urgent = True
            self._dirty = True
        self._changed.set()

    def finish(self) -> None:
        self.done = True
        self.finished_at = time.monotonic()
        self._changed.set()

    async def follow(self) -> AsyncIterator[tuple[str, dict]]:
        """Every event so far, then new ones as they come, until the run ends."""
        sent = 0
        while True:
            while sent < len(self.events):
                yield self.events[sent]
                sent += 1
            if self.done:
                return
            self._changed.clear()
            if sent < len(self.events) or self.done:
                continue
            await self._changed.wait()


_runs: dict[uuid.UUID, Run] = {}


def _forget_old() -> None:
    now = time.monotonic()
    for chat_id, run in list(_runs.items()):
        if run.done and run.finished_at and now - run.finished_at > KEEP_FINISHED_S:
            del _runs[chat_id]


def active(chat_id: uuid.UUID) -> Run | None:
    _forget_old()
    run = _runs.get(chat_id)
    return run if run and not run.done else None


def latest(chat_id: uuid.UUID) -> Run | None:
    _forget_old()
    return _runs.get(chat_id)


def live_ids() -> set[uuid.UUID]:
    """The persisted runs whose tasks are alive in this process."""
    _forget_old()
    return {run.run_id for run in _runs.values() if run.run_id is not None}


async def flush(run: Run) -> None:
    """Write the run's progress to its answer_runs row: called by the pump on its cadence,
    at step boundaries, and once more with the terminal status when the run ends."""
    if run.run_id is None:
        return
    run._dirty = False
    run._urgent = False
    run._last_flush = time.monotonic()
    try:
        await run_state.save(run)
    except Exception:  # a failed progress write cannot fail the answer
        logger.exception("answer run progress write failed for run %s", run.run_id)


async def _pump(run: Run) -> None:
    """Refreshes the run's persisted progress: urgent writes at step boundaries, the rest
    at most every FLUSH_S seconds."""
    while not run.done:
        await asyncio.sleep(PUMP_TICK_S)
        if run._urgent or (run._dirty and time.monotonic() - run._last_flush >= FLUSH_S):
            await flush(run)


def start(chat_id: uuid.UUID,
          work: Callable[[Run], Coroutine[Any, Any, None]],
          run_id: uuid.UUID | None = None) -> Run:
    """Run `work(run)` in the background; it emits events on the run. With `run_id`, the
    run's progress is also persisted (the row was created by the API layer)."""
    run = Run(chat_id, run_id)
    _runs[chat_id] = run

    async def main() -> None:
        try:
            await work(run)
        except asyncio.CancelledError:
            if not run.user_cancelled:
                # The process is shutting down mid-answer, not the lawyer stopping it:
                # leave the row 'running' with a fresh heartbeat; the next process's
                # startup sweep marks it interrupted (or starts it again when no answer
                # text was written yet).
                try:
                    await asyncio.shield(flush(run))
                except asyncio.CancelledError:
                    pass        # the loop is going down; the last periodic flush stands
                raise
            run.cancelled = True
            run.emit("cancelled", {})
        except Exception as exc:  # noqa: BLE001 - report all failures at the task boundary
            while isinstance(exc, ExceptionGroup) and len(exc.exceptions) == 1:
                exc = exc.exceptions[0]
            status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else (
                getattr(exc, "status_code", None))
            phases = {data["name"]: data["state"] for kind, data in run.events if kind == "step"}
            phase = next((name for name in reversed(phases) if phases[name] == "active"), None)
            logger.error("answer run failed for chat %s (%s, phase=%s, status=%s)",
                         chat_id, type(exc).__name__, phase, status)
            run.emit("error", {"timed_out": True} if isinstance(exc, TimeoutError) else (
                {"unavailable": True} if llm.unavailable(exc) else {}))
        run.finish()
        if run.run_id is not None:
            await flush(run)

    run.task = asyncio.create_task(main())
    if run_id is not None:
        run.pump = asyncio.create_task(_pump(run))
    return run


async def cancel(chat_id: uuid.UUID, wait_s: float = 5.0) -> bool:
    """Cancel the chat's run and wait briefly for it to finish its cleanup. The persisted
    row is left 'cancelled' (not 'interrupted'), and the run leaves memory at once."""
    run = active(chat_id)
    if run is None or run.task is None:
        return False
    run.user_cancelled = True
    run.task.cancel()
    if run.pump is not None:
        run.pump.cancel()
    await asyncio.wait({run.task}, timeout=wait_s)
    _runs.pop(chat_id, None)
    return True


def all_active() -> list[Run]:
    """The runs this process is still answering (shutdown flushes their progress)."""
    return [run for run in _runs.values() if not run.done]
