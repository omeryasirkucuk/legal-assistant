"""Run resilience: a restart cannot lose a question or its progress, a lost connection
cannot stop an answer, and only the lawyer's own cancel interrupts one. All answers are
mocked: no model is called here.

The test client's ASGI transport only returns once the app call ends, so a hanging answer
cannot be read mid-stream: the ask request runs as its own task, and cancelling that task
is the client walking away (a reload, a closed tab, a lost connection)."""

import asyncio
import inspect
import uuid
from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import create_async_engine

from legal_api.agent.answer import Event, step_event
from legal_api.api import chats
from legal_api.chat import run_state, runs
from legal_api.config import get_settings
from legal_api.db.app_models import AnswerRun, Chat, User
from legal_api.db.session import get_sessionmaker
from legal_api.main import create_app
from tests.accounts import register_invited

_created: list[str] = []


def _email(prefix: str) -> str:
    """A fresh address; its user (and, by cascade, its chats and runs) is deleted after
    the test."""
    email = f"{prefix}-{uuid.uuid4().hex[:8]}@example.com"
    _created.append(email)
    return email


@pytest.fixture(autouse=True)
async def _delete_test_users():
    yield
    if not _created:
        return
    engine = create_async_engine(get_settings().database_url)
    async with engine.begin() as conn:
        await conn.execute(text("DELETE FROM users WHERE email = ANY(:emails)"),
                           {"emails": list(_created)})
    await engine.dispose()
    _created.clear()
    runs._runs.clear()      # no run of a deleted chat may linger into another test


async def _client() -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://test")


def _mock_answer(monkeypatch, gate: asyncio.Event, *, deltas: tuple[str, ...] = (),
                 calls: list | None = None):
    """An answer that reports progress and then waits: run it, then simulate the restart."""

    async def answer(_question, _history, _previous, holder, **kwargs):
        if calls is not None:
            calls.append(kwargs.get("power").name if kwargs.get("power") else None)
        yield step_event("analyse", "done")
        for chunk in deltas:
            yield Event("delta", {"text": chunk})
        yield step_event("search", "active")
        await gate.wait()
        holder["result"] = SimpleNamespace(
            text="Cevap", structure=dict, usage=kwargs["usage"], timings={}, trace={},
            ledger=[])
        yield Event("final", {"text": "Cevap"})

    monkeypatch.setattr(chats, "turn_events", answer)


async def _rows(chat_id: uuid.UUID) -> list[AnswerRun]:
    async with get_sessionmaker()() as session:
        return list(await session.scalars(select(AnswerRun).where(
            AnswerRun.chat_id == chat_id).order_by(AnswerRun.created_at, AnswerRun.id)))


async def _messages(c: AsyncClient, chat_id: str) -> list[dict]:
    return (await c.get(f"/chats/{chat_id}/messages")).json()


async def _wait(check, timeout_s: float = 10.0):
    """Poll a sync or async check; background tasks need the loop to progress."""

    async def once() -> bool:
        outcome = check()
        if inspect.isawaitable(outcome):
            outcome = await outcome
        return bool(outcome)

    for _ in range(int(timeout_s / 0.05)):
        if await once():
            return True
        await asyncio.sleep(0.05)
    return await once()


async def _ask(c: AsyncClient, chat_id: str, question: str) -> asyncio.Task:
    """Sends the question as its own request and returns once the run is live. Cancel the
    task to walk away; let it finish to read the whole stream."""
    task = asyncio.create_task(c.post(f"/chats/{chat_id}/messages",
                                      json={"content": question}))
    assert await _wait(lambda: runs.active(uuid.UUID(chat_id)) is not None), \
        "the answer never started"
    return task


def _kill(run: runs.Run) -> None:
    """What a restart does to a live run: its process simply stops existing. The task's
    cleanup leaves a last 'running' snapshot, as the shutdown path does."""
    run.pump.cancel()
    run.task.cancel()


async def test_restart_marks_written_runs_interrupted_and_leaves_them(monkeypatch):
    gate = asyncio.Event()
    _mock_answer(monkeypatch, gate, deltas=("Kısmi yanıt",))

    async with await _client() as c:
        await register_invited(c, _email("interrupted"), "Test")
        chat_id = (await c.post("/chats", json={"content": "Kira sorusu"})).json()["id"]
        post = await _ask(c, chat_id, "Kira sorusu")

        chat_pk = uuid.UUID(chat_id)
        run = runs.active(chat_pk)
        _kill(run)
        await asyncio.gather(run.task, return_exceptions=True)
        post.cancel()                            # the browser got nothing anyway
        runs._runs.clear()                       # the process is gone

        restarted: list[AnswerRun] = []

        async def requeue(row):
            restarted.append(row)
            return False

        await run_state.sweep(requeue)
        row, = await _rows(chat_pk)
        # The answer had started writing: interrupted, never restarted on its own, so no
        # answer is paid for twice without the lawyer asking for it.
        assert row.status == "interrupted" and row.text_so_far == "Kısmi yanıt"
        assert restarted == []
        # A reload replays the saved progress and says the answer was cut short.
        replay = await c.get(f"/chats/{chat_id}/run")
        assert replay.status_code == 200 and "Kısmi yanıt" in replay.text
        assert '"interrupted": true' in replay.text
        gate.set()


async def test_restart_requeues_a_run_that_had_written_nothing(monkeypatch):
    gate = asyncio.Event()
    calls: list = []
    _mock_answer(monkeypatch, gate, calls=calls)

    async with await _client() as c:
        await register_invited(c, _email("requeued"), "Test")
        chat_id = (await c.post("/chats", json={"content": "Kira sorusu"})).json()["id"]
        post = await _ask(c, chat_id, "Kira sorusu")

        chat_pk = uuid.UUID(chat_id)
        run = runs.active(chat_pk)
        _kill(run)
        await asyncio.gather(run.task, return_exceptions=True)
        post.cancel()
        runs._runs.clear()                       # the process is gone

        await run_state.sweep(chats.requeue_answer)
        # The sweep started the same question again: only the cheap early phases had run.
        assert len(calls) == 2
        assert runs.active(chat_pk) is not None
        old, new = await _rows(chat_pk)
        assert old.status == "interrupted" and not old.text_so_far
        assert new.status == "running"

        gate.set()

        async def answered() -> bool:
            return (await _messages(c, chat_id))[-1]["content"] == "Cevap"

        assert await _wait(answered)
        assert [m["content"] for m in await _messages(c, chat_id)] == ["Kira sorusu", "Cevap"]


async def test_a_hanging_answer_is_followed_live_from_memory(monkeypatch):
    gate = asyncio.Event()
    _mock_answer(monkeypatch, gate)

    async with await _client() as c:
        await register_invited(c, _email("live"), "Test")
        chat_id = (await c.post("/chats", json={"content": "Kira sorusu"})).json()["id"]
        post = await _ask(c, chat_id, "Kira sorusu")

        # A reload while the answer streams: the live run is followed from its first event.
        follow = asyncio.create_task(c.get(f"/chats/{chat_id}/run"))
        await asyncio.sleep(0.1)
        gate.set()
        replay = await follow
        assert replay.status_code == 200
        assert '"analyse"' in replay.text and '"search"' in replay.text
        await asyncio.gather(post, return_exceptions=True)


async def test_a_lost_connection_never_stops_the_answer(monkeypatch):
    gate = asyncio.Event()
    _mock_answer(monkeypatch, gate, deltas=("Cevap parçası",))

    async with await _client() as c:
        await register_invited(c, _email("disconnect"), "Test")
        chat_id = (await c.post("/chats", json={"content": "Kira sorusu"})).json()["id"]
        post = await _ask(c, chat_id, "Kira sorusu")
        post.cancel()                            # the connection is gone
        await asyncio.gather(post, return_exceptions=True)

        chat_pk = uuid.UUID(chat_id)
        assert runs.active(chat_pk) is not None    # the run did not notice the disconnect
        gate.set()

        async def answered() -> bool:
            return (await _messages(c, chat_id))[-1]["content"] == "Cevap"

        assert await _wait(answered)
        # Nobody watched, yet the answer was saved and the run closed as done.

        async def closed() -> bool:
            return (await _rows(chat_pk))[-1].status == "done"

        assert await _wait(closed)


async def test_cancel_is_the_only_interruption_and_is_idempotent(monkeypatch):
    gate = asyncio.Event()
    _mock_answer(monkeypatch, gate)

    async with await _client() as c:
        await register_invited(c, _email("cancel"), "Test")
        chat_id = (await c.post("/chats", json={"content": "Kira sorusu"})).json()["id"]
        post = await _ask(c, chat_id, "Kira sorusu")

        chat_pk = uuid.UUID(chat_id)
        assert (await c.post(f"/chats/{chat_id}/run/cancel")).status_code == 204
        assert (await c.post(f"/chats/{chat_id}/run/cancel")).status_code == 204  # harmless
        row, = await _rows(chat_pk)
        assert row.status == "cancelled"           # not "interrupted": stopped on purpose
        # The question left with its cancelled answer; a reload shows nothing running.
        assert await _messages(c, chat_id) == []
        assert (await c.get(f"/chats/{chat_id}/run")).status_code == 204
        await asyncio.gather(post, return_exceptions=True)
        gate.set()


async def test_progress_is_flushed_on_a_cadence_not_per_event(monkeypatch):
    monkeypatch.setattr(runs, "FLUSH_S", 0.2)
    monkeypatch.setattr(runs, "PUMP_TICK_S", 0.01)
    flushed: list[tuple[str, bool]] = []

    async def spy(run):
        flushed.append((run.text, run.done))

    monkeypatch.setattr(run_state, "save", spy)

    async def work(run: runs.Run) -> None:
        run.emit("step", {"name": "analyse", "state": "active"})
        await asyncio.sleep(0.05)                 # let the step boundary flush land
        for _ in range(30):
            run.emit("delta", {"text": "x"})
        await asyncio.sleep(0.35)                 # longer than the flush interval
        run.emit("step", {"name": "analyse", "state": "done"})

    run = runs.start(uuid.uuid4(), work, run_id=uuid.uuid4())
    await run.task
    # The step boundary flushed at once (before the flush interval), the thirty deltas
    # flushed as one batch on the interval (not one by one), and the end flushed
    # immediately — the step that ends with the answer merges into that last flush.
    assert flushed == [("", False), ("x" * 30, False), ("x" * 30, True)]


async def test_a_chat_keeps_the_progress_of_its_last_two_runs_only():
    async with get_sessionmaker()() as session:
        user = User(email=f"cap-{uuid.uuid4().hex[:8]}@example.com",
                    name="Test", password_hash="")
        session.add(user)
        await session.flush()
        chat = Chat(user_id=user.id, title="Soru")
        session.add(chat)
        await session.commit()
        chat_pk = chat.id
        try:
            for i in range(3):
                await run_state.create(chat_pk, uuid.uuid4(), f"Soru {i}", None)
            kept = [row.question for row in await _rows(chat_pk)]
            assert kept == ["Soru 1", "Soru 2"]
        finally:
            await session.delete(chat)
            await session.delete(user)
            await session.commit()
