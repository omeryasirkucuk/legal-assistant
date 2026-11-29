"""Build the title-only index from Bedesten's public legislation directory."""

from __future__ import annotations

import argparse
import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import date, datetime, timedelta
from functools import partial

import asyncpg

from legal_api.clock import istanbul_date
from legal_api.config import get_settings
from legal_api.corpus.ingest import asyncpg_dsn
from legal_api.sources.bedesten_statutes import MAX_PAGE_SIZE, BedestenStatutes, InstrumentRecord
from legal_api.sources.gateway import Gateway, SourceBlocked, SourceError
from legal_api.sources.gazette import gazette_titles, is_gazette_ref

logger = logging.getLogger(__name__)

_LOCK = 807042136
_DELTA_INTERVAL_S = 60 * 60
_OVERLAP = timedelta(days=7)
_GAZETTE_SYNC = "@gazette"
_MAX_GAZETTE_BACKFILL = timedelta(days=100)

_UPSERT = """
INSERT INTO instrument_registry (
    statute_id, number, title, kind, gazette_date, gazette_no, url, registered_at
) VALUES ($1,$2,$3,$4,$5,$6,$7,$8)
ON CONFLICT (statute_id) DO UPDATE SET
    number=excluded.number, title=excluded.title,
    kind=excluded.kind, gazette_date=excluded.gazette_date, gazette_no=excluded.gazette_no,
    url=excluded.url, registered_at=excluded.registered_at, fetched_at=now()
WHERE (instrument_registry.number, instrument_registry.title,
       instrument_registry.kind, instrument_registry.gazette_date, instrument_registry.gazette_no,
       instrument_registry.url, instrument_registry.registered_at)
IS DISTINCT FROM (excluded.number, excluded.title, excluded.kind,
       excluded.gazette_date, excluded.gazette_no, excluded.url, excluded.registered_at)
"""


async def _once_after_cooldown[T](operation: Callable[[], Awaitable[T]]) -> T:
    try:
        return await operation()
    except SourceBlocked as blocked:
        if "HTTP 429" not in str(blocked):
            raise
        logger.warning("Title directory rate-limited, retrying once after %.0fs", blocked.retry_after)
        await asyncio.sleep(blocked.retry_after + 1)
        return await operation()


async def save_registry_records(conn: asyncpg.Connection, records: list[InstrumentRecord]) -> None:
    rows = []
    for item in records:
        ref = item.ref
        bedesten = ref.statute_id.isdigit() and ref.number.isdigit() and ref.title and ref.kind
        if not bedesten and not is_gazette_ref(ref):
            raise SourceError("Official directory returned an incomplete instrument record")
        rows.append((ref.statute_id, ref.number, ref.title, ref.kind,
                     item.gazette_date, str(ref.gazette_no) if ref.gazette_no else None, ref.url,
                     item.registered_at))
    await conn.executemany(_UPSERT, rows)


async def bootstrap(conn: asyncpg.Connection, statutes: BedestenStatutes,
                    kinds: tuple[str, ...] = ()) -> None:
    available = await _once_after_cooldown(statutes.registry_types)
    if set(kinds) - available.keys():
        raise ValueError("Unknown Bedesten instrument type")
    for kind in kinds or tuple(available):
        state = await conn.fetchrow(
            "SELECT next_page, complete FROM instrument_registry_sync WHERE kind=$1", kind,
        )
        if state and state["complete"]:
            continue
        page = state["next_page"] if state else 1
        while True:
            total, records = await _once_after_cooldown(partial(statutes.registry_page, kind, page))
            offset = (page - 1) * MAX_PAGE_SIZE
            if len(records) != min(MAX_PAGE_SIZE, max(0, total - offset)):
                raise SourceError(f"Incomplete {kind} title directory page {page}")
            done = page * MAX_PAGE_SIZE >= total
            async with conn.transaction():
                await save_registry_records(conn, records)
                await conn.execute("""
                    INSERT INTO instrument_registry_sync (kind, next_page, complete, synced_at)
                    VALUES ($1, $2, $3, CASE WHEN $3 THEN now() END)
                    ON CONFLICT (kind) DO UPDATE SET next_page=excluded.next_page,
                       complete=excluded.complete, synced_at=excluded.synced_at
                """, kind, page + 1, done)
            if page == 1 or page % 10 == 0 or done:
                logger.info("%s title registry %s/%s rows", kind, offset + len(records), total)
            if done:
                break
            page += 1


async def refresh_due(conn: asyncpg.Connection, statutes: BedestenStatutes) -> None:
    states = await conn.fetch("""
        SELECT kind, synced_at FROM instrument_registry_sync
        WHERE kind <> $1 AND complete AND synced_at <= now() - interval '1 day'
        ORDER BY kind
    """, _GAZETTE_SYNC)
    for state in states:
        kind = state["kind"]
        # The source search orders by registration time. Revisit one week of boundary rows
        # to account for same-day insertions and page movement.
        cutoff: datetime = state["synced_at"].replace(tzinfo=None) - _OVERLAP
        page = 1
        while True:
            total, records = await _once_after_cooldown(
                partial(statutes.registry_page, kind, page, recent=True),
            )
            if len(records) != min(MAX_PAGE_SIZE, max(0, total - (page - 1) * MAX_PAGE_SIZE)):
                raise SourceError(f"Incomplete {kind} title delta page {page}")
            await save_registry_records(conn, records)
            if (page * MAX_PAGE_SIZE >= total
                    or (records and records[-1].registered_at is not None
                        and records[-1].registered_at < cutoff)):
                break
            page += 1
        await conn.execute("UPDATE instrument_registry_sync SET synced_at=now() WHERE kind=$1", kind)
        logger.info("%s title delta complete after %s pages", kind, page)


async def sync_gazette(conn: asyncpg.Connection, gateway: Gateway, *, today: date) -> None:
    through = await conn.fetchval(
        "SELECT published_through FROM instrument_registry_sync WHERE kind=$1", _GAZETTE_SYNC,
    )
    if through is None:
        bedesten_latest = await conn.fetchval("""
            SELECT max(registered_at)::date FROM instrument_registry
            WHERE statute_id NOT LIKE 'gazette:%'
        """)
        if bedesten_latest is None:
            return
        through = max(bedesten_latest - _OVERLAP, today - _MAX_GAZETTE_BACKFILL)
    if through >= today:
        return
    while through < today:
        day = through + timedelta(days=1)
        records = await _once_after_cooldown(partial(gazette_titles, gateway, day))
        async with conn.transaction():
            await save_registry_records(conn, records)
            # Revisit today's main issue and late supplements on the next due pass.
            await conn.execute("""
                INSERT INTO instrument_registry_sync (kind, complete, synced_at, published_through)
                VALUES ($1, true, now(), $2)
                ON CONFLICT (kind) DO UPDATE SET
                    synced_at=excluded.synced_at, published_through=excluded.published_through
            """, _GAZETTE_SYNC, min(day, today - timedelta(days=1)))
        through = day
        if records:
            logger.info("Gazette titles for %s: %s", day, len(records))


async def _run(*, full: bool, kinds: tuple[str, ...] = ()) -> None:
    if get_settings().protected_data:
        if full:
            logger.info("Public title sync is disabled in protected mode")
        return
    conn = await asyncpg.connect(asyncpg_dsn(), timeout=5, command_timeout=30)
    try:
        if not await conn.fetchval("SELECT pg_try_advisory_lock($1)", _LOCK):
            if full:
                raise RuntimeError("A title registry sync is already running")
            return
        gateway = Gateway(min_interval=2)
        try:
            statutes = BedestenStatutes(gateway)
            if full:
                await bootstrap(conn, statutes, kinds)
            else:
                try:
                    await refresh_due(conn, statutes)
                except (SourceError, ValueError) as exc:
                    logger.warning("Bedesten title delta paused (%s)", type(exc).__name__)
            gazette_due = not kinds and (full or await conn.fetchval("""
                SELECT NOT EXISTS (
                    SELECT 1 FROM instrument_registry_sync
                    WHERE kind=$1 AND synced_at > now() - interval '23 hours'
                )
            """, _GAZETTE_SYNC))
            if gazette_due:
                await sync_gazette(conn, gateway, today=istanbul_date())
        finally:
            await gateway.aclose()
    finally:
        await conn.close()


async def registry_delta_loop() -> None:
    while True:
        # Leave startup to the API and let the release job own the initial crawl.
        await asyncio.sleep(_DELTA_INTERVAL_S)
        try:
            await _run(full=False)
        except (SourceError, ValueError, OSError, TimeoutError, asyncpg.PostgresError) as exc:
            logger.warning("Title directory delta paused (%s)", type(exc).__name__)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--type", action="append", default=[], help="Limit to a Bedesten type")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    asyncio.run(_run(full=True, kinds=tuple(args.type)))


if __name__ == "__main__":
    main()
