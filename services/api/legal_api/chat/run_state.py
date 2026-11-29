"""Persistent answer-run state: the answer_runs table and the startup sweep.

A run's progress is flushed here (chat/runs.py) so that an API restart cannot lose the
question or the answer written so far. On startup the sweep marks every 'running' row that
no longer has a live task as 'interrupted'; a run that had written no answer text yet is
started again right away (the research cache makes its early phases nearly free), a run
that had is left for the lawyer to send again — no answer is ever paid for twice without
consent. Rows are claimable by design: each has a unique id and an owning process with a
heartbeat, so several API workers could later adopt them with SELECT ... FOR UPDATE
SKIP LOCKED; today one process serves all runs.
"""

from __future__ import annotations

import logging
import os
import socket
import uuid
from datetime import UTC, datetime, timedelta
from typing import Protocol

from sqlalchemy import delete, select

from legal_api.db.app_models import AnswerRun
from legal_api.db.session import get_sessionmaker

logger = logging.getLogger(__name__)
# Uvicorn configures only its own loggers, so an app logger's INFO would reach no
# handler: give the sweep's startup line a console handler of its own.
logger.addHandler(logging.StreamHandler())
logger.setLevel(logging.INFO)
logger.propagate = False

# This process's identity, written on every row it owns; the heartbeat is updated_at.
OWNER = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"
RUNS_PER_CHAT = 2            # a chat keeps the persisted progress of its last runs
KEEP_TERMINAL_S = 24 * 3600  # done/cancelled rows are dead weight after a day
WRITER_PHASES = {"answer", "write", "compose", "calculate"}


class Requeuer(Protocol):
    """Starts a stored question's answer again; the API layer supplies this."""

    async def __call__(self, row: AnswerRun) -> bool: ...


def cheap_restart(row: AnswerRun) -> bool:
    """True when the run stopped before the writer produced any answer text: starting it
    again costs (almost) nothing, so the sweep may do it on its own. A run that already
    produced LLM answer output is never restarted automatically — the lawyer is asked."""
    return not row.text_so_far and row.phase not in WRITER_PHASES


async def create(chat_id: uuid.UUID, message_id: uuid.UUID, question: str,
                 power: str | None) -> uuid.UUID:
    """Insert the running row; keep only the newest RUNS_PER_CHAT rows of the chat."""
    async with get_sessionmaker()() as session:
        row = AnswerRun(id=uuid.uuid4(), chat_id=chat_id, message_id=message_id,
                        status="running", question=question, power=power, text_so_far="",
                        steps=[], events=[], owner=OWNER)
        session.add(row)
        await session.flush()
        stale = (await session.scalars(select(AnswerRun.id)
                 .where(AnswerRun.chat_id == chat_id, AnswerRun.id != row.id)
                 .order_by(AnswerRun.created_at.desc(), AnswerRun.id)
                 .offset(RUNS_PER_CHAT - 1))).all()
        if stale:
            await session.execute(delete(AnswerRun).where(AnswerRun.id.in_(stale)))
        await session.commit()
        return row.id


async def save(run) -> None:
    """Write the run's snapshot; `run` is a chat.runs.Run with a run_id."""
    status = "cancelled" if run.cancelled else ("done" if run.done else "running")
    async with get_sessionmaker()() as session:
        row = await session.get(AnswerRun, run.run_id)
        if row is None:
            return
        row.status = status
        row.phase = run.phase
        row.text_so_far = run.text
        row.steps = list(run.steps.values())
        row.events = run.summary
        row.updated_at = datetime.now(UTC)
        await session.commit()


async def latest(chat_id: uuid.UUID) -> AnswerRun | None:
    """The chat's newest persisted run, whatever its state."""
    async with get_sessionmaker()() as session:
        return await session.scalar(select(AnswerRun).where(AnswerRun.chat_id == chat_id)
                                    .order_by(AnswerRun.created_at.desc(), AnswerRun.id)
                                    .limit(1))


async def sweep(requeue: Requeuer) -> None:
    """Startup: every 'running' row whose task no longer exists was cut short by the
    restart. Mark it interrupted; a run that had written no answer text yet is queued
    again immediately, the rest are left for the lawyer to send again. (With several API
    workers, a live worker's rows would be told apart by their fresh heartbeat and left
    alone; today one process serves all runs.)"""
    from legal_api.chat import runs

    async with get_sessionmaker()() as session:
        snapshots = (await session.scalars(
            select(AnswerRun).where(AnswerRun.status == "running"))).all()
    live = runs.live_ids()
    interrupted = restarted = 0
    for row in snapshots:
        if row.id in live:          # a run this process is already answering
            continue
        async with get_sessionmaker()() as session:
            current = await session.scalar(
                select(AnswerRun).where(AnswerRun.id == row.id, AnswerRun.status == "running"))
            if current is None:      # something finished or swept it meanwhile
                continue
            current.status = "interrupted"
            current.updated_at = datetime.now(UTC)
            await session.commit()
        interrupted += 1
        if not cheap_restart(row):
            continue
        try:
            if await requeue(row):
                restarted += 1
        except Exception:  # a failed restart leaves the row interrupted, nothing is lost
            logger.exception("could not re-queue interrupted answer run %s", row.id)
    # Terminal rows older than a day are dead weight: the answer itself lives in messages.
    async with get_sessionmaker()() as session:
        cutoff = datetime.now(UTC) - timedelta(seconds=KEEP_TERMINAL_S)
        await session.execute(delete(AnswerRun).where(
            AnswerRun.status.in_(("done", "cancelled")), AnswerRun.updated_at < cutoff))
        await session.commit()
    logger.info("startup sweep: %d answer runs cut short by the restart "
                "(%d restarted, %d left for the lawyer to send again)",
                interrupted, restarted, interrupted - restarted)
