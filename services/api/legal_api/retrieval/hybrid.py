"""Hybrid search over the local decision corpus.

Full-text (Postgres `turkish` configuration) and vector (multilingual-e5) rankings are fused
with Reciprocal Rank Fusion, then collapsed to one hit per decision. Every hit carries the
decision's structured citation fields straight from the database.
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from datetime import date
from itertools import groupby

import asyncpg

from legal_api.corpus.chunking import Chunk, majority_text, section_weights
from legal_api.embeddings import embed_query
from legal_api.grounding.normalize import tr_fold

# Full-text matching uses any_terms() (see migration "any_terms"): a passage matches if it
# contains any of the query's terms and is ranked by how many and how close. Requiring all
# terms (websearch_to_tsquery) returns nothing for natural-language questions, because no
# passage contains "hangi", "kac", "midir" and the legal terms together.
RRF_K = 60
CANDIDATES = 50
MAX_QUERIES = 4
DECISION_POOL = 36
MIN_TERM_COVERAGE = 0.44
MIN_RANK_SCORE = 0.022
MIN_RELATIVE_SCORE = 0.25
# Boosts are deliberately smaller than a retrieval vote.
_CIVIL_CHAMBERS = {
    "tenancy": {3, 6}, "labour": {9, 10, 22}, "family": {2},
    "enforcement": {6, 8, 12, 19}, "commercial": {6, 11, 15, 19, 23},
    "consumer": {3, 13}, "inheritance": {1, 7, 8, 14},
    "property": {1, 5, 7, 8, 14}, "compensation": {4, 10, 17},
}
_CIVIL = re.compile(r"\b(\d+)\. hukuk dairesi\b")
_QUERY_FILLER = frozenset({
    "hangi", "nedir", "nasıl", "karar", "yargı", "emsal", "olara", "uygul",
    "midir", "mudur", "mıdır", "müdür",
})


_FTS_SQL = """
SELECT id FROM corpus_chunks
WHERE tsv @@ any_terms('turkish', $1)
ORDER BY ts_rank_cd(tsv, any_terms('turkish', $1)) DESC
LIMIT $2
"""
_EXACT_SQL = """
SELECT id FROM corpus_chunks
WHERE tsv @@ plainto_tsquery('turkish', $1)
ORDER BY ts_rank_cd(tsv, plainto_tsquery('turkish', $1)) DESC, id
LIMIT $2
"""
_VECTOR_SQL = """SELECT id FROM corpus_chunks WHERE embedding IS NOT NULL
                 ORDER BY embedding <=> $1 LIMIT $2"""
_HITS_SQL = """
SELECT c.id AS chunk_id, c.start_char, c.text AS passage,
       d.id, d.chamber, d.case_no, d.decision_no, d.decision_date, d.url
FROM corpus_chunks c JOIN corpus_decisions d ON d.id = c.decision_id
WHERE c.id = ANY($1::bigint[])
"""


@dataclass(frozen=True)
class Hit:
    decision_id: str
    chamber: str
    case_no: str | None
    decision_no: str | None
    decision_date: date | None
    url: str
    passage: str
    passage_start: int
    score: float


def fuse(rankings: list[list[int]], k: int = RRF_K) -> dict[int, float]:
    scores: dict[int, float] = {}
    for ranking in rankings:
        for rank, item in enumerate(ranking):
            scores[item] = scores.get(item, 0.0) + 1.0 / (k + rank + 1)
    return scores


def query_terms(text: str) -> set[str]:
    return {word[:5] for word in re.findall(r"[^\W_]+", tr_fold(text))
            if len(word) >= 3 or word.isdigit()}


def query_variants(query: str, variants: tuple[str, ...]) -> tuple[str, ...]:
    unique: dict[str, str] = {}
    for phrase in (query, *variants):
        phrase = phrase.strip()
        if phrase:
            unique.setdefault(tr_fold(phrase), phrase)
    return tuple(unique.values())[:MAX_QUERIES]


def _court_weight(chamber: str, area: str) -> float:
    name = tr_fold(chamber)
    if area == "criminal":
        return 0.14 if "ceza" in name else -0.12 if "hukuk" in name else 0.0
    preferred = _CIVIL_CHAMBERS.get(area)
    if preferred is None:
        return 0.0
    if "ceza" in name:
        return -0.12
    number = _CIVIL.search(name)
    if number and int(number[1]) in preferred:
        return 0.14
    return 0.06 if "hukuk genel kurulu" in name else 0.0


def _recent_weight(decision_date: date | None) -> float:
    years = date.today().year - decision_date.year if decision_date else 5
    return max(0, min(5, 5 - years)) * 0.01


def _hit(row: asyncpg.Record, passage: str, start: int, score: float) -> Hit:
    return Hit(
        decision_id=row["id"], chamber=row["chamber"], case_no=row["case_no"],
        decision_no=row["decision_no"], decision_date=row["decision_date"], url=row["url"],
        passage=passage, passage_start=start, score=score,
    )


async def _rerank(conn: asyncpg.Connection, phrases: tuple[str, ...], area: str,
                  limit: int) -> list[Hit]:
    terms = [words for phrase in phrases if (words := query_terms(phrase) - _QUERY_FILLER)]
    if not terms or limit <= 0:
        return []
    rankings = []
    exact_rankings = [
        [r["id"] for r in await conn.fetch(_EXACT_SQL, phrase, CANDIDATES)] for phrase in phrases
    ]
    if await conn.fetchval("SELECT EXISTS (SELECT 1 FROM corpus_chunks WHERE embedding IS NOT NULL)"):
        vectors = await asyncio.to_thread(lambda: [embed_query(phrase) for phrase in phrases])
        rankings.extend([
            [r["id"] for r in await conn.fetch(_VECTOR_SQL, vector, CANDIDATES)]
            for vector in vectors
        ])
    elif not any(exact_rankings):
        rankings.append([r["id"] for r in await conn.fetch(_FTS_SQL, phrases[0], CANDIDATES)])
    scores = fuse(rankings)
    exact_scores = fuse(exact_rankings)
    for chunk, value in exact_scores.items():
        scores[chunk] = scores.get(chunk, 0.0) + 1.5 * value
    selected = sorted(scores, key=lambda chunk: (-scores[chunk], chunk))
    decisions = {r["id"]: r["decision_id"] for r in await conn.fetch(
        "SELECT id, decision_id FROM corpus_chunks WHERE id=ANY($1::bigint[])", selected,
    )}
    candidates: dict[str, float] = {}
    for chunk in selected:
        if chunk not in decisions:
            continue
        candidates.setdefault(decisions[chunk], scores[chunk])
        if len(candidates) >= DECISION_POOL:
            break
    if not candidates:
        return []
    documents = {r["id"]: r for r in await conn.fetch(
        "SELECT id,chamber,case_no,decision_no,decision_date,url,text FROM corpus_decisions "
        "WHERE id=ANY($1::text[])", list(candidates),
    )}
    records = await conn.fetch(
        "SELECT id, decision_id, ordinal, start_char, text FROM corpus_chunks "
        "WHERE decision_id=ANY($1::text[]) ORDER BY decision_id, ordinal", list(candidates),
    )
    best = []
    for decision_id, group in groupby(records, key=lambda row: row["decision_id"]):
        doc = documents[decision_id]
        majority = majority_text(doc["text"])
        rows = [row for row in group if row["start_char"] < len(majority)]
        chunks = [
            Chunk(row["ordinal"], row["start_char"],
                  row["text"][:len(majority) - row["start_char"]].rstrip()) for row in rows
        ]
        prior = _court_weight(doc["chamber"], area) + _recent_weight(doc["decision_date"])
        best_hit = None
        base = candidates[decision_id]
        for row, chunk, section in zip(rows, chunks, section_weights(majority, chunks), strict=True):
            tokens = query_terms(chunk.text)
            coverage = max((len(words & tokens) / len(words) for words in terms), default=0.0)
            chunk_id = row["id"]
            if coverage < MIN_TERM_COVERAGE and chunk_id not in exact_scores:
                continue
            vote = scores.get(chunk_id, 0.0) / base
            score = base * (0.65 + 0.35 * vote + 0.45 * coverage + section + prior)
            if best_hit is None or score > best_hit.score:
                best_hit = _hit(doc, chunk.text, chunk.start, score)
        if best_hit is not None:
            best.append(best_hit)

    floor = max(MIN_RANK_SCORE, MIN_RELATIVE_SCORE * max((h.score for h in best), default=0.0))
    unique = {}
    for hit in sorted(best, key=lambda hit: (-hit.score, hit.decision_id)):
        if hit.score < floor:
            break
        identity = (hit.chamber, hit.case_no, hit.decision_no)
        unique.setdefault(identity if hit.case_no and hit.decision_no else hit.decision_id, hit)
    return list(unique.values())[:limit]


async def search(conn: asyncpg.Connection, query: str, limit: int = 10, *,
                 variants: tuple[str, ...] = (), area: str | None = None) -> list[Hit]:
    if area is not None or variants:
        return await _rerank(conn, query_variants(query, variants), area or "other", limit)
    fts_ids = [r["id"] for r in await conn.fetch(_FTS_SQL, query, CANDIDATES)]
    vector_ids = []
    if await conn.fetchval("SELECT EXISTS (SELECT 1 FROM corpus_chunks WHERE embedding IS NOT NULL)"):
        vector = await asyncio.to_thread(embed_query, query)
        vector_ids = [r["id"] for r in await conn.fetch(_VECTOR_SQL, vector, CANDIDATES)]
    scores = fuse([fts_ids, vector_ids])
    rows = {r["chunk_id"]: r for r in await conn.fetch(_HITS_SQL, list(scores))}

    best: dict[str, Hit] = {}
    for chunk_id, score in sorted(scores.items(), key=lambda kv: kv[1], reverse=True):
        row = rows[chunk_id]
        if row["id"] in best:
            continue
        best[row["id"]] = _hit(row, row["passage"], row["start_char"], score)
        if len(best) == limit:
            break
    return list(best.values())
