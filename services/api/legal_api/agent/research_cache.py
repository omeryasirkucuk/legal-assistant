"""Cache of the research layer's result for independently asked questions.

The expensive layers of an answer — candidate search, decision-model screening, live
statute recovery, case-law search — depend only on the question and the chosen power,
not on the conversation or the answer written from them. Their result is therefore
cached per (normalised question, power): statute sources as (law number, label)
references re-resolved against statute_articles at hit time, so article text lives in
one place; decision passages and anything else not in the database are embedded in the
row. The understand and write layers always run: a hit pays one understand and one
write call, and the research layer costs nothing.

Only independent "new" questions are cached (the caller marks them); follow-ups,
reformats and direct turns never read or write the cache, and in protected mode the
cache is off entirely. A row dies after a TTL, whenever the statute corpus is
re-synced, or when one of its references no longer resolves — the whole row is then
stale, research runs again and the row is rewritten.
"""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import replace
from hashlib import sha256

import asyncpg

from legal_api import llm
from legal_api.agent.power import POWERS, Power
from legal_api.agent.research import Research
from legal_api.agent.research import research as run_research
from legal_api.agent.sources import Source, SourceFinder, article_document
from legal_api.agent.statute_recovery import pending_persistence
from legal_api.agent.understand import Understanding
from legal_api.config import get_settings
from legal_api.grounding.normalize import tr_fold
from legal_api.retrieval.statutes import get_article
from legal_api.sources.types import Court

MAX_EMBEDDED_CHARS = 48_000    # a source larger than this is left out of the cached row
PERSIST_WAIT_S = 20.0          # how long a save waits for background law indexing

_LOCKS: dict[str, asyncio.Lock] = {}   # one research flight per cache key per process

_IDX_SOURCE = re.compile(r"article:idx:(\d+)$")
_LIVE_SOURCE = "article:live:"


def cache_key(question: str, power: Power) -> str:
    """One key per question asked the same way: Turkish-folded, punctuation dropped,
    whitespace squeezed. The conversation is not part of it; only independent new
    questions are cached at all."""
    words = re.findall(r"\w+", tr_fold(question), flags=re.UNICODE)
    return sha256(f"retrieval-v3|{power.name}|{' '.join(words)}".encode()).hexdigest()


def _local_status(hit) -> str:
    return f"Local official edition fetched {hit.fetched_at.date()}"


async def research(db: asyncpg.Pool, finder: SourceFinder, question: str, u: Understanding,
                   usage: llm.Usage, progress, power: Power = POWERS["balanced"], *,
                   cacheable: bool = False) -> Research:
    """`research` with the cache in front of it. `cacheable`: the turn is an independent
    new question (not a follow-up, not attached documents); anything else, and protected
    mode, runs the research layer unchanged. The per-key lock makes one flight of
    concurrent identical questions; the second caller replays the stored result."""
    settings = get_settings()
    if not cacheable or settings.protected_data:
        return await run_research(db, finder, question, u, usage, progress, power)
    key = cache_key(question, power)
    async with _LOCKS.setdefault(key, asyncio.Lock()):
        row = await _read(db, key, settings)
        if row is not None:
            sources = await _replay(db, finder, row)
            if sources is not None:
                async with db.acquire() as conn:
                    await conn.execute("UPDATE research_cache SET hits = hits + 1 WHERE key = $1",
                                       key)
                return Research(sources, {**json.loads(row["trace"]), "cache": "hit"})
        found = await run_research(db, finder, question, u, usage, progress, power)
        pending_titles = (found.trace.get("local_coverage_gaps")
                          and found.trace.get("official_statute_recovery")
                          in {"no_verified_provisions", "partial"})
        first_publication = any((finder.ledger.identity(s.evidence) or "").startswith(
            _LIVE_SOURCE + "gazette:",
        ) for s in found.sources)
        if not pending_titles and not first_publication:
            await _store(db, finder, key, found, settings)
        found.trace["cache"] = "stale" if row is not None else "miss"
        return found


async def _read(db: asyncpg.Pool, key: str, settings) -> asyncpg.Record | None:
    async with db.acquire() as conn:
        return await conn.fetchrow(
            "SELECT statute_refs, embedded, trace FROM research_cache "
            "WHERE key = $1 AND created_at > now() - make_interval(days => $2)",
            key, settings.cached_research_ttl_days)


async def _replay(db: asyncpg.Pool, finder: SourceFinder, row: asyncpg.Record) -> list[Source] | None:
    """The sources the cached research found, rebuilt against the current corpus. None
    when a stored reference no longer resolves: the corpus changed, the row is stale."""
    sources: list[Source] = []
    async with db.acquire() as conn:
        for ref in json.loads(row["statute_refs"]):
            hit = await get_article(conn, ref["law"], ref["label"])
            if hit is None:
                return None
            source = finder.article_source(hit)
            if ref.get("document") is not None:
                source = replace(source, document=ref["document"])
            if ref.get("status"):
                source = replace(source, source_status=ref["status"])
            sources.append(source)
        for item in json.loads(row["embedded"]):
            source = await _replay_embedded(conn, finder, item)
            if source is None:
                return None
            sources.append(source)
    return sources


async def _replay_embedded(conn: asyncpg.Connection, finder: SourceFinder,
                           item: dict) -> Source | None:
    kind = item["kind"]
    if kind == "decision" and "text" not in item:
        record = await conn.fetchrow(
            "SELECT chamber, case_no, decision_no, decision_date, url, text "
            "FROM corpus_decisions WHERE id = $1", item["sid"])
        if record is None:
            return None
        court = item.get("court")
        evidence = finder.ledger.add_decision(
            source_id=item["sid"], chamber=record["chamber"], case_no=record["case_no"],
            decision_no=record["decision_no"], decision_date=record["decision_date"],
            url=record["url"], text=record["text"], court=Court(court) if court else None)
    else:
        evidence = finder.ledger.add_record(source_id=item["sid"], kind=kind,
                                            citation=item["citation"], text=item["text"],
                                            url=item.get("url", ""))
    return Source(evidence, item["document"], item.get("match"), item.get("status", ""))


async def _store(db: asyncpg.Pool, finder: SourceFinder, key: str, found: Research,
                 settings) -> None:
    """Split the research result into statute references and embedded sources, and keep
    the row within its cap. A source the index cannot re-verify is left out rather than
    cached (a law recovered live is being indexed in the background; the save waits for
    that once)."""
    refs: list[dict] = []
    embedded: list[dict] = []
    unresolved: list[str] = []
    async with db.acquire() as conn:
        for source in found.sources:
            sid = finder.ledger.identity(source.evidence)
            if sid is None:
                continue
            if source.evidence.kind == "article":
                ref = await _article_ref(conn, sid, source)
                if ref is not None:
                    refs.append(ref)
                elif sid.startswith(_LIVE_SOURCE):
                    unresolved.append(sid)
                continue
            item = await _embedded_entry(conn, sid, source)
            if item is not None:
                embedded.append(item)
        if unresolved and (pending := pending_persistence()):
            await asyncio.wait(pending, timeout=PERSIST_WAIT_S)
            for sid in unresolved:
                source = next(s for s in found.sources
                              if finder.ledger.identity(s.evidence) == sid
                              and s.evidence.kind == "article")
                ref = await _article_ref(conn, sid, source)
                if ref is not None:
                    refs.append(ref)
        await conn.execute(
            """INSERT INTO research_cache (key, statute_refs, embedded, trace, hits, created_at)
               VALUES ($1, $2::jsonb, $3::jsonb, $4::jsonb, 0, now())
               ON CONFLICT (key) DO UPDATE
               SET statute_refs = EXCLUDED.statute_refs, embedded = EXCLUDED.embedded,
                   trace = EXCLUDED.trace, created_at = now()""",
            key, _json(refs), _json(embedded), _json(found.trace))
        await conn.execute(
            "DELETE FROM research_cache WHERE created_at < "
            "(SELECT created_at FROM research_cache ORDER BY created_at DESC OFFSET $1 LIMIT 1)",
            settings.cached_research_rows - 1)


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


async def _article_ref(conn: asyncpg.Connection, sid: str, source: Source) -> dict | None:
    """The (law number, label) pair a hit re-reads the article from, with the document
    text kept when the source presented it differently (a followed reference). None: the
    article is not (or not yet) in the local index, so it is not cached."""
    if match := _IDX_SOURCE.fullmatch(sid):
        row = await conn.fetchrow(
            "SELECT law_number, label FROM statute_articles WHERE id = $1", int(match.group(1)))
    elif sid.startswith(_LIVE_SOURCE):
        statute_id, _, label = sid.removeprefix(_LIVE_SOURCE).rpartition(":")
        row = await conn.fetchrow(
            "SELECT law_number, label FROM statute_articles "
            "WHERE statute_id = $1 AND label = $2 LIMIT 1", statute_id, label)
    else:
        return None
    if row is None:
        return None
    ref = {"law": row["law_number"], "label": row["label"]}
    hit = await get_article(conn, ref["law"], ref["label"])
    if hit is None or source.document != article_document(hit):
        ref["document"] = source.document
    if source.source_status and (hit is None or source.source_status != _local_status(hit)):
        ref["status"] = source.source_status
    return ref


async def _embedded_entry(conn: asyncpg.Connection, sid: str, source: Source) -> dict | None:
    """A source that is not a statute article: a decision passage, a calculation. The
    long text of a decision the public archive holds is re-read from it at hit time;
    everything else is embedded here."""
    evidence = source.evidence
    item = {"kind": evidence.kind, "sid": sid, "document": source.document,
            "match": source.case_match, "status": source.source_status}
    if evidence.kind == "decision":
        item["court"] = evidence.court
        if await conn.fetchval("SELECT 1 FROM corpus_decisions WHERE id = $1", sid):
            return item
    item["citation"] = evidence.citation
    item["url"] = evidence.url
    item["text"] = evidence.text
    return None if len(item["text"]) > MAX_EMBEDDED_CHARS else item
