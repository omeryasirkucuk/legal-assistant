from datetime import date, datetime
from unittest.mock import AsyncMock

import asyncpg
import pytest

from legal_api.corpus.ingest import asyncpg_dsn
from legal_api.corpus.instrument_registry import (
    _once_after_cooldown,
    bootstrap,
    refresh_due,
    save_registry_records,
)
from legal_api.retrieval.instruments import find_instrument
from legal_api.sources.bedesten_statutes import InstrumentRecord
from legal_api.sources.gateway import SourceBlocked, SourceError
from legal_api.sources.types import StatuteRef


def record(number, title=None):
    return InstrumentRecord(
        StatuteRef(
            str(number), str(number), title or f"Örnek Kurum Yönetmeliği {number}", "KKY", "27159",
            f"https://www.mevzuat.gov.tr/mevzuat?MevzuatNo={number}&MevzuatTur=7&MevzuatTertip=5",
        ),
        date(2009, 3, 4),
        datetime(2009, 3, 4, 12),
    )


@pytest.fixture
async def conn():
    conn = await asyncpg.connect(asyncpg_dsn())
    transaction = conn.transaction()
    await transaction.start()
    try:
        yield conn
    finally:
        await transaction.rollback()
        await conn.close()


async def test_title_lookup_requires_unambiguous_official_name(conn):
    title = "Mal Alımı İhaleleri Uygulama Yönetmeliği"
    ref = record(12917, title)
    await save_registry_records(conn, [ref, ref])
    assert await find_instrument(conn, title.upper()) == ref.ref
    assert await find_instrument(conn, "Mal Alımı İhaleleri Uygulama Yönetmeliğ") == ref.ref
    assert await find_instrument(conn, "İhaleler") is None
    assert await find_instrument(conn, "", "12917") is None
    await save_registry_records(conn, [record(2, title)])
    assert await find_instrument(conn, title) is None
    assert await find_instrument(conn, title, "12917") == ref.ref


async def test_bootstrap_resumes_committed_pages_and_updates_delta(conn):
    class Directory:
        fail = True

        def __init__(self):
            self.pages = []

        async def registry_types(self):
            return {"KKY": 21}

        async def registry_page(self, kind, page, *, recent=False):
            self.pages.append((kind, page, recent))
            if recent:
                return 1, [record(21, "Güncel Kurum Yönetmeliği")]
            if page == 2 and self.fail:
                raise SourceError("interrupted")
            nums = range(1, 21) if page == 1 else (21,)
            return 21, [record(n) for n in nums]

    directory = Directory()
    with pytest.raises(SourceError, match="interrupted"):
        await bootstrap(conn, directory)
    assert await conn.fetchval("SELECT next_page FROM instrument_registry_sync") == 2
    assert await conn.fetchval("SELECT count(*) FROM instrument_registry") == 20
    directory.fail = False
    await bootstrap(conn, directory)
    await bootstrap(conn, directory)
    assert directory.pages == [("KKY", 1, False), ("KKY", 2, False), ("KKY", 2, False)]
    assert await conn.fetchval("SELECT count(*) FROM instrument_registry") == 21

    await conn.execute("UPDATE instrument_registry_sync SET synced_at=now() - interval '2 days'")
    await refresh_due(conn, directory)
    await refresh_due(conn, directory)
    assert directory.pages[-1] == ("KKY", 1, True)
    assert (await find_instrument(conn, "Güncel Kurum Yönetmeliği")).number == "21"
    assert await conn.fetchval("SELECT count(*) FROM instrument_registry") == 21


async def test_cooldown_retries_only_429_once(monkeypatch):
    from legal_api.corpus import instrument_registry

    sleep = AsyncMock()
    monkeypatch.setattr(instrument_registry.asyncio, "sleep", sleep)
    operation = AsyncMock(side_effect=[SourceBlocked("HTTP 429", 3), SourceBlocked("HTTP 429", 8)])
    with pytest.raises(SourceBlocked, match="429"):
        await _once_after_cooldown(operation)
    sleep.assert_awaited_once_with(4)
    assert operation.await_count == 2

    operation = AsyncMock(side_effect=SourceBlocked("HTTP 403"))
    with pytest.raises(SourceBlocked, match="403"):
        await _once_after_cooldown(operation)
    assert operation.await_count == 1
