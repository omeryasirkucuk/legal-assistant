"""The research cache: a repeated independent question skips search, screening, live
recovery and case law, and replays the stored sources.

Everything runs offline: the research layer is faked, or its sub-layers are patched and
counted, and the database is the local test database. The research_cache table must
exist there first (`uv run --locked alembic upgrade head`)."""

import asyncio
import json
from datetime import UTC, date, datetime
from types import SimpleNamespace

import asyncpg
import pytest

from legal_api import llm
from legal_api.agent import pipeline, research_cache
from legal_api.agent import research as research_module
from legal_api.agent.atoms import Segment
from legal_api.agent.power import POWERS
from legal_api.agent.research import Research
from legal_api.agent.screen import Screened
from legal_api.agent.sources import Source, SourceFinder
from legal_api.agent.understand import Understanding
from legal_api.agent.write import Written
from legal_api.config import Settings
from legal_api.corpus import statutes as corpus_statutes
from legal_api.corpus.ingest import asyncpg_dsn
from legal_api.grounding.evidence import EvidenceLedger
from legal_api.retrieval.statutes import get_article
from legal_api.sources.gateway import Gateway

LAW = "99901"
DECISION_ID = "test:decision-1"


async def _pool() -> asyncpg.Pool:
    return await asyncpg.create_pool(asyncpg_dsn(), min_size=1)


async def _seed(conn: asyncpg.Connection) -> None:
    await conn.execute("DELETE FROM statute_articles WHERE law_number = $1", LAW)
    now = datetime.now(UTC)
    for i, (label, text) in enumerate([("1", "Birinci madde metni."),
                                       ("2", "İkinci madde metni.")]):
        await conn.execute(
            "INSERT INTO statute_articles (law_number, law_title, statute_id, kind, label, "
            "position, heading, section, text, url, fetched_at) "
            "VALUES ($1, 'Test Kanunu', 'test-law-99901', 'main', $2, $3, 'Başlık', '', $4, "
            "'https://example.com/law', $5)", LAW, label, i, text, now)
    await conn.execute(
        "INSERT INTO corpus_decisions (id, source, chamber, case_no, decision_no, "
        "decision_date, url, text, raw_sha256) VALUES "
        "($1, 'test', 'Test Dairesi', '2024/1', '2024/2', $2, 'https://example.com/decision', "
        "'Kararın tam metni.', 'sha256') ON CONFLICT (id) DO NOTHING",
        DECISION_ID, date(2024, 3, 4))


@pytest.fixture(autouse=True)
async def _clean_database():
    pool = await _pool()
    try:
        async with pool.acquire() as conn:
            if not await conn.fetchval("SELECT to_regclass('research_cache') IS NOT NULL"):
                pytest.fail("research_cache table is missing; run `uv run --locked alembic upgrade head`")
            await conn.execute("DELETE FROM research_cache")
            await _seed(conn)
        yield
        async with pool.acquire() as conn:
            await conn.execute("DELETE FROM research_cache")
            await conn.execute("DELETE FROM statute_articles WHERE law_number = $1", LAW)
            await conn.execute("DELETE FROM corpus_decisions WHERE id = $1", DECISION_ID)
    finally:
        await pool.close()


def _fake_research(calls: list) -> object:
    """The research layer as a black box: one indexed article plus one decision passage."""

    async def run(db, finder, question, u, usage, progress, power=POWERS["balanced"], **_k):
        calls.append(question)
        async with db.acquire() as conn:
            hit = await get_article(conn, LAW, "1")
        sources = []
        if hit is not None:
            sources.append(finder.article_source(hit))
        evidence = finder.ledger.add_decision(
            source_id=DECISION_ID, chamber="Test Dairesi", case_no="2024/1",
            decision_no="2024/2", decision_date=date(2024, 3, 4),
            url="https://example.com/decision", text="Kararın tam metni.")
        sources.append(Source(evidence, "Karar pasajı", "direct", "Yargıtay kararı"))
        return Research(sources, {"decisions": 1, "direct_decisions": 1,
                                  "case_law_searched": True})

    return run


def _progress(*_args, **_kwargs) -> None:
    pass


async def _run(pool, question, cacheable=True):
    finder = SourceFinder(EvidenceLedger(), pool, Gateway())
    return await research_cache.research(pool, finder, question, Understanding(), llm.Usage(),
                                        _progress, POWERS["balanced"], cacheable=cacheable)


async def _rows(pool, sql, *args):
    async with pool.acquire() as conn:
        return await conn.fetch(sql, *args)


async def test_second_ask_replays_research_without_running_it(monkeypatch):
    calls: list = []
    monkeypatch.setattr(research_cache, "run_research", _fake_research(calls))
    pool = await _pool()
    try:
        first = await _run(pool, "Kira sözleşmesi nasıl feshedilir?")
        second = await _run(pool, "Kira sözleşmesi nasıl feshedilir?")
        folded = await _run(pool, "KİRA  SÖZLEŞMESİ nasıl feshedilir?!")   # same key
        assert len(calls) == 1
        assert first.trace["cache"] == "miss"
        assert second.trace["cache"] == "hit"
        assert folded.trace["cache"] == "hit"
        assert second.trace["case_law_searched"] is True     # the stored trace came back
        assert [s.evidence.key for s in second.sources] == ["E1", "E2"]
        article, decision = second.sources
        assert (article.evidence.kind, decision.evidence.kind) == ("article", "decision")
        assert article.evidence.text == "Birinci madde metni."
        assert article.evidence.citation == first.sources[0].evidence.citation
        assert "Birinci madde metni." in article.document
        assert decision.evidence.text == "Kararın tam metni."   # re-read from the archive
        assert decision.evidence.citation == first.sources[1].evidence.citation
        assert decision.document == "Karar pasajı"
        assert decision.case_match == "direct"
        assert decision.source_status == "Yargıtay kararı"
        hits, = await _rows(pool, "SELECT hits FROM research_cache")
        assert hits["hits"] == 2
        refs, = await _rows(pool, "SELECT statute_refs FROM research_cache")
        assert [r["law"] for r in json.loads(refs["statute_refs"])] == [LAW]
    finally:
        await pool.close()


async def test_unresolvable_reference_marks_the_row_stale_and_refreshes_it(monkeypatch):
    calls: list = []
    monkeypatch.setattr(research_cache, "run_research", _fake_research(calls))
    pool = await _pool()
    try:
        question = "Kira sözleşmesi nasıl feshedilir?"
        await _run(pool, question)
        await _rows(pool, f"DELETE FROM statute_articles WHERE law_number = '{LAW}'")
        second = await _run(pool, question)      # the reference no longer resolves
        assert len(calls) == 2
        assert second.trace["cache"] == "stale"
        third = await _run(pool, question)       # the rewritten row: only the decision
        assert third.trace["cache"] == "hit"
        assert [s.evidence.kind for s in third.sources] == ["decision"]
    finally:
        await pool.close()


async def test_expired_row_is_a_miss(monkeypatch):
    calls: list = []
    monkeypatch.setattr(research_cache, "run_research", _fake_research(calls))
    pool = await _pool()
    try:
        question = "Zamanaşımı süresi nedir?"
        first = await _run(pool, question)
        await _rows(pool, "UPDATE research_cache SET created_at = now() - interval '15 days'")
        second = await _run(pool, question)
        assert len(calls) == 2
        assert (first.trace["cache"], second.trace["cache"]) == ("miss", "miss")
    finally:
        await pool.close()


async def test_corpus_sync_empties_the_cache(monkeypatch):
    calls: list = []
    monkeypatch.setattr(research_cache, "run_research", _fake_research(calls))
    pool = await _pool()
    try:
        await _run(pool, "İcra takibi nasıl başlatılır?")

        async def fake_index_law(_conn, _statutes, number):
            return SimpleNamespace(title=f"Kanun {number}")

        monkeypatch.setattr(corpus_statutes, "index_law", fake_index_law)
        await corpus_statutes.sync(["123"])
        count, = await _rows(pool, "SELECT count(*) AS n FROM research_cache")
        assert count["n"] == 0
    finally:
        await pool.close()


async def test_protected_mode_never_reads_or_writes_the_cache(monkeypatch):
    calls: list = []
    monkeypatch.setattr(research_cache, "run_research", _fake_research(calls))
    monkeypatch.setattr(research_cache, "get_settings",
                        lambda: Settings(_env_file=None, data_mode="protected"))
    pool = await _pool()
    try:
        first = await _run(pool, "Kira sözleşmesi nasıl feshedilir?")
        second = await _run(pool, "Kira sözleşmesi nasıl feshedilir?")
        assert len(calls) == 2
        assert "cache" not in first.trace and "cache" not in second.trace
        count, = await _rows(pool, "SELECT count(*) AS n FROM research_cache")
        assert count["n"] == 0
    finally:
        await pool.close()


async def test_followup_and_reformat_turns_are_not_cached(monkeypatch):
    calls: list = []
    monkeypatch.setattr(research_cache, "run_research", _fake_research(calls))

    async def fake_understand(*_args, **_kwargs):
        return Understanding(task="lookup")

    async def fake_write(_question, _u, _sources, _usage, _instruction, **_kwargs):
        yield Written([Segment("Cevap", ())], "Cevap", [])

    monkeypatch.setattr(pipeline, "understand", fake_understand)
    monkeypatch.setattr(pipeline, "write", fake_write)
    pool = await _pool()
    try:
        for _ in range(2):    # a follow-up: search_text carries the previous question
            holder: dict = {}
            async for _ in pipeline.answer_events(
                    "Peki kıdem tazminatı?", result=holder,
                    search_text="<previous_question>…</previous_question>\nPeki kıdem tazminatı?",
                    cacheable=True):
                pass
        assert len(calls) == 2
        count, = await _rows(pool, "SELECT count(*) AS n FROM research_cache")
        assert count["n"] == 0
    finally:
        await pool.close()


async def test_concurrent_identical_questions_share_one_research_flight(monkeypatch):
    calls: list = []
    started, release = asyncio.Event(), asyncio.Event()

    async def run(db, finder, question, u, usage, progress, power=POWERS["balanced"], **_k):
        calls.append(question)
        started.set()
        await release.wait()
        async with db.acquire() as conn:
            hit = await get_article(conn, LAW, "1")
        return Research([finder.article_source(hit)], {"kept": [f"{hit.law_number}/{hit.label}"]})

    monkeypatch.setattr(research_cache, "run_research", run)
    pool = await _pool()
    try:
        question = "Aynı soru eşzamanlı olarak"
        first = asyncio.create_task(_run(pool, question))
        await started.wait()
        second = asyncio.create_task(_run(pool, question))
        await asyncio.sleep(0.1)          # the second caller waits on the lock
        assert len(calls) == 1
        release.set()
        r1, r2 = await asyncio.gather(first, second)
        assert (r1.trace["cache"], r2.trace["cache"]) == ("miss", "hit")
        assert r2.sources[0].evidence.key == "E1"
    finally:
        await pool.close()


async def test_row_cap_keeps_only_the_newest_rows(monkeypatch):
    calls: list = []
    monkeypatch.setattr(research_cache, "run_research", _fake_research(calls))
    settings = Settings(_env_file=None, cached_research_ttl_days=14, cached_research_rows=3)
    monkeypatch.setattr(research_cache, "get_settings", lambda: settings)
    pool = await _pool()
    try:
        for i in range(5):
            await _rows(pool, "INSERT INTO research_cache (key, statute_refs, embedded, trace, "
                              "hits, created_at) VALUES ($1, '[]', '[]', '{}', 0, "
                              "now() - make_interval(hours => $2))", f"old{i}", 10 - i)
        question = "Yeni ve kap dolu"
        result = await _run(pool, question)
        assert result.trace["cache"] == "miss"
        keys = [r["key"] for r in await _rows(pool, "SELECT key FROM research_cache "
                                                    "ORDER BY created_at DESC")]
        assert len(keys) == 3
        assert keys[0] == research_cache.cache_key(question, POWERS["balanced"])
        assert set(keys[1:]) == {"old4", "old3"}
    finally:
        await pool.close()


async def test_answer_events_runs_the_research_layers_once_for_a_repeated_question(monkeypatch):
    """End to end, with the answer pipeline mocked only at understand and write: the
    second answer replays the stored research, so search, screening, live recovery and
    case law each run exactly once, while the answer is written fresh both times."""
    counters: dict = {}
    pool = await _pool()
    async with pool.acquire() as conn:
        hit = await get_article(conn, LAW, "1")
    assert hit is not None

    async def candidates(_db, _question, _u):
        counters["search"] = counters.get("search", 0) + 1
        return research_module.Candidates([hit], {hit.id}, [])

    async def screen(_ask, hits, _usage, _instructions):
        counters["screen"] = counters.get("screen", 0) + 1
        return [Screened(h, 0.9) for h in hits]

    async def recover(*_args, **_kwargs):
        counters["recover"] = counters.get("recover", 0) + 1
        return [], "not_needed"

    async def follow_references(*_args, **_kwargs):
        return []

    async def decisions_for(_self, *_args, **_kwargs):
        counters["decisions"] = counters.get("decisions", 0) + 1
        return []

    async def understand(*_args, **_kwargs):
        return Understanding(task="consultation", characterisation="kira sözleşmesinin feshi")

    async def write(_question, _u, sources, _usage, _instruction, **_kwargs):
        counters["write"] = counters.get("write", 0) + 1
        keys = tuple(s.evidence.key for s in sources)
        assert keys, "the writer must receive the replayed sources"
        yield Written([Segment("Cevap", keys)], "Cevap", [])

    monkeypatch.setattr(research_module, "candidates", candidates)
    monkeypatch.setattr(research_module, "screen", screen)
    monkeypatch.setattr(research_module, "recover", recover)
    monkeypatch.setattr(research_module, "follow_references", follow_references)
    monkeypatch.setattr(SourceFinder, "decisions_for", decisions_for)
    monkeypatch.setattr(pipeline, "understand", understand)
    monkeypatch.setattr(pipeline, "write", write)

    question = "Kira sözleşmesi nasıl feshedilir?"
    traces = []
    try:
        for _ in range(2):
            holder: dict = {}
            async for _ in pipeline.answer_events(question, result=holder, cacheable=True):
                pass
            traces.append(holder["result"].trace)
    finally:
        await pool.close()
    assert [t["cache"] for t in traces] == ["miss", "hit"]
    assert counters == {"search": 1, "screen": 2, "recover": 1, "decisions": 1, "write": 2}
