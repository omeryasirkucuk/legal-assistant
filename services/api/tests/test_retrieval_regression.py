"""Measure real local retrieval against the quality audit's synthetic questions."""

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

import asyncpg
import pytest
from pgvector.asyncpg import register_vector

from legal_api.retrieval.hybrid import Hit, search
from legal_api.retrieval.instruments import find_instrument
from legal_api.retrieval.statutes import (
    indexed_laws,
    law_number_of,
    search_statutes,
)

API_ROOT = Path(__file__).resolve().parents[1]
QUESTIONS = API_ROOT.parents[1] / "eval" / "regression" / "questions.jsonl"
REPORT = API_ROOT / "var" / "regression" / "retrieval.json"
DEFAULT_DSN = "postgresql://legal:legal@127.0.0.1:15433/legal_regression"
CUTOFFS = (1, 5, 10)


@pytest.fixture(scope="module")
def questions():
    return [json.loads(line) for line in QUESTIONS.read_text(encoding="utf-8").splitlines()]


def test_retrieval_fixture(questions):
    assert len(questions) >= 28
    assert len({q["id"] for q in questions}) == len(questions)
    for q in questions:
        assert q["question"] and q["alan"] and q["hedefler"]
        assert all(t["law_number"] and t["label"] for t in q["hedefler"])
        if "discovery" in q:
            assert q["discovery"]["instrument_name"]
        if "case_law" in q:
            target = q["case_law"]
            assert target["chambers"] and target["concepts"]
            assert target["area"] and target["search_phrases"]
            if target.get("expected_passage_rank") is not None:
                assert 1 <= target["expected_passage_rank"] <= 10
                assert target["expected_passage"]["decision_id"]
                assert target["expected_passage"]["passage_start"] >= 0


def hit_rates(ranks):
    rates = {}
    for cutoff in CUTOFFS:
        hits = sum(rank is not None and rank <= cutoff for rank in ranks)
        rates[f"top_{cutoff}"] = {
            "hits": hits,
            "total": len(ranks),
            "rate": hits / len(ranks) if ranks else None,
        }
    return rates


def statute_rank(hits, targets):
    wanted = {(t["law_number"], t["label"]) for t in targets}
    positions = {
        (hit.law_number, hit.label): rank
        for rank, hit in enumerate(hits, 1)
        if (hit.law_number, hit.label) in wanted
    }
    return max(positions.values()) if wanted == positions.keys() else None


def passage_record(hit: Hit, rank: int) -> dict:
    return {
        "rank": rank,
        "decision_id": hit.decision_id,
        "chamber": hit.chamber,
        "case_no": hit.case_no,
        "decision_no": hit.decision_no,
        "decision_date": hit.decision_date.isoformat() if hit.decision_date else None,
        "url": hit.url,
        "passage_start": hit.passage_start,
        "passage": hit.passage,
        "score": hit.score,
    }


def passage_rank(passages, target):
    accepted = list(target.get("other_relevant_passages", ()))
    if expected := target.get("expected_passage"):
        accepted.append(expected)
    identities = {(p["decision_id"], p["passage_start"]) for p in accepted}
    return next((
        h["rank"] for h in passages if (h["decision_id"], h["passage_start"]) in identities
    ), None)


async def measure_question(conn, q, laws, indexed_articles, registry_available):
    question = q["question"]
    targets = q["hedefler"]
    numbers = sorted({t["law_number"] for t in targets})
    covered = all((t["law_number"], t["label"]) in indexed_articles for t in targets)
    statute_hits = await search_statutes(conn, question, limit=10)
    result = {
        "id": q["id"],
        "question": question,
        "targets": targets,
        "statute_indexed": covered,
        "statute_rank": statute_rank(statute_hits, targets),
        "statute_filtered_rank": None,
    }
    if covered:
        filtered = await search_statutes(conn, question, limit=10, laws=numbers)
        result["statute_filtered_rank"] = statute_rank(filtered, targets)
    if "discovery" in q:
        name = q["discovery"]["instrument_name"]
        resolved_number = law_number_of(name, laws)
        registered = await find_instrument(conn, name) if registry_available else None
        registry_number = None
        if registered:
            registry_number = registered.number if registered.kind == "KANUN" else f"R{registered.number}"
        result["discovery"] = {
            "instrument_name": name,
            "indexed_law_number": resolved_number,
            "registry_law_number": registry_number,
            "matches_target": resolved_number in numbers or registry_number in numbers,
        }
    if "case_law" in q:
        target = q["case_law"]
        hits = await search(conn, question, limit=10, area=target["area"],
                            variants=tuple(target["search_phrases"]))
        passages = [passage_record(hit, rank) for rank, hit in enumerate(hits, 1)]
        result["case_law"] = {
            "target": target,
            "reviewed": "expected_passage_rank" in target,
            "passage_rank": passage_rank(passages, target),
            "passages": passages,
        }
    return result


async def test_retrieval_regression(questions, monkeypatch):
    dsn = os.environ.get("REGRESSION_DATABASE_URL", DEFAULT_DSN)
    if urlsplit(dsn).hostname not in ("localhost", "127.0.0.1", "::1") or urlsplit(dsn).query:
        pytest.fail("REGRESSION_DATABASE_URL must point directly to a loopback database")
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    try:
        conn = await asyncpg.connect(dsn, timeout=2, command_timeout=30)
    except (OSError, TimeoutError, asyncpg.InvalidCatalogNameError):
        pytest.skip("Local regression database is unavailable")

    try:
        async with conn.transaction(isolation="repeatable_read", readonly=True):
            if not await conn.fetchval(
                "SELECT to_regclass('statute_articles') IS NOT NULL "
                "AND to_regclass('corpus_chunks') IS NOT NULL "
                "AND to_regclass('corpus_decisions') IS NOT NULL"
            ):
                pytest.skip("Local regression database has no corpus schema")
            corpus = dict(await conn.fetchrow("""
                SELECT (SELECT count(*) FROM statute_articles) AS articles,
                       (SELECT count(DISTINCT law_number) FROM statute_articles) AS instruments,
                       (SELECT count(*) FROM corpus_decisions) AS decisions,
                       (SELECT count(*) FROM corpus_chunks) AS chunks,
                       (SELECT count(embedding) FROM corpus_chunks) AS embedded_chunks
            """))
            if not corpus["articles"] or not corpus["decisions"] or not corpus["chunks"]:
                pytest.skip("Local regression database has no populated corpus")
            if corpus["chunks"] != corpus["embedded_chunks"]:
                pytest.skip("Local regression corpus is still being embedded")

            await register_vector(conn)
            laws = await indexed_laws(conn)
            indexed_articles = {
                (r["law_number"], r["label"]) for r in await conn.fetch(
                    "SELECT law_number, label FROM statute_articles"
                )
            }
            registry_available = await conn.fetchval(
                "SELECT to_regclass('instrument_registry') IS NOT NULL",
            )
            results = [
                await measure_question(conn, q, laws, indexed_articles, registry_available)
                for q in questions
            ]
    finally:
        await conn.close()

    decision_cases = [r["case_law"] for r in results if "case_law" in r]
    reviewed = [r for r in decision_cases if r["reviewed"]]
    discovery_cases = [r["discovery"] for r in results if "discovery" in r]
    summary = {
        "statutes": hit_rates([r["statute_rank"] for r in results]),
        "statutes_filtered": hit_rates([
            r["statute_filtered_rank"] for r in results if r["statute_indexed"]
        ]),
        "case_law": hit_rates([r["passage_rank"] for r in reviewed]),
        "case_law_pending_review": len(decision_cases) - len(reviewed),
        "discovery_local": {
            "matches": sum(r["matches_target"] for r in discovery_cases),
            "total": len(discovery_cases),
        },
    }
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    report = {"corpus": corpus, "summary": summary, "questions": results}
    with TemporaryDirectory(dir=REPORT.parent) as tmp_dir:
        pending = Path(tmp_dir) / REPORT.name
        pending.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        pending.replace(REPORT)
    print(json.dumps({"corpus": corpus, "summary": summary}, ensure_ascii=False))
    print(f"Retrieval report: {REPORT}")
