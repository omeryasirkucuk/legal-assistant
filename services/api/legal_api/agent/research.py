"""Find the sources an answer is written from.

Candidates come from a statute search on the question and on every issue the understanding
step named (in the statutes' own words), plus the articles it named, read from the local
index. The decision model judges each candidate against the question and its legal
characterisation; the clear ones and the best of the rest are kept, the articles they refer
to are followed, and court decisions are added when the answer depends on practice.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from time import monotonic

import asyncpg

from legal_api import llm
from legal_api.agent.follow import Followed, follow_references
from legal_api.agent.power import POWERS, Power
from legal_api.agent.screen import ANSWERS, NEEDED, screen
from legal_api.agent.sources import Source, SourceFinder, eids_contract_articles
from legal_api.agent.statute_recovery import (
    DIRECT_RULE,
    keep_recovered_laws,
    recover,
)
from legal_api.agent.understand import Understanding
from legal_api.retrieval.hybrid import fuse
from legal_api.retrieval.statutes import (
    StatuteHit,
    get_article,
    neighbours,
    procedure_siblings,
    search_statute_queries,
)

PER_QUERY = 12
MAX_CANDIDATES = 90    # all results of up to 7 searches of 12
MAX_ARTICLES = 12
RELEVANT = 0.6        # kept when among the best, below the "answers" threshold
ISSUE_MIN = 0.3       # an issue's best result is kept unless judged below this
ISSUE_TOP = 3         # an issue's source is chosen among its own top results first
HINT_MIN = 0.2        # a named article is kept unless judged below this
MAX_SIBLINGS = 6
NEIGHBOUR_OF = 4       # the best kept articles whose neighbours are judged too
NEIGHBOUR_SPAN = 3
MAX_NEIGHBOURS = 3
SEARCH_DECISIONS = 5    # decision passages kept when the lawyer asked for decisions
SEARCH_LIVE = 6         # decisions read from live search then
NEARBY_BUDGET_S = 3
REFERENCE_BUDGET_S = 5
SUPPLEMENTAL_RECOVERY_S = 10
EIDS_CONTRACT_RECOVERY_S = 4
ISSUE_CHECK_ARTICLES = 2


@dataclass
class Research:
    sources: list[Source] = field(default_factory=list)
    trace: dict = field(default_factory=dict)


def screening_question(question: str, u: Understanding) -> str:
    return f"{question}\n(Legal characterisation: {u.characterisation})" \
        if u.characterisation else question


@dataclass
class Candidates:
    hits: list[StatuteHit]
    hinted: set[int]                 # articles the understanding step named
    per_issue: list[list[int]]       # each issue's best results, best first
    missing_hints: list[tuple[str, str]] = field(default_factory=list)


async def candidates(db: asyncpg.Pool, question: str, u: Understanding) -> Candidates:
    """Fused search results plus the named articles."""
    queries = [question, *(phrase for _, phrase in u.issues)]
    async with db.acquire() as conn:
        lists = await search_statute_queries(conn, queries, limit=PER_QUERY)
        hinted = [await get_article(conn, law, art) for law, art in u.statute_hints]
    by_id = {h.id: h for hits in lists for h in hits}
    scores = fuse([[h.id for h in hits] for hits in lists])
    # Every result of every search is judged: cutting the fused list lost the enforcement
    # article whenever only the question's own search ranked it.
    ranked = [by_id[i] for i in sorted(scores, key=lambda i: -scores[i])][:MAX_CANDIDATES]
    ranked_ids = {r.id for r in ranked}
    per_issue = [[h.id for h in hits if h.id in ranked_ids] for hits in lists[1:]]
    hints = {h.id: h for h in hinted if h is not None}
    for h in hints.values():
        if h.id not in ranked_ids:
            ranked.append(h)
    return Candidates(ranked, set(hints), per_issue,
                      [hint for hint, hit in zip(u.statute_hints, hinted, strict=True)
                       if hit is None])


def select(scored: list[tuple[StatuteHit, float | None]], found: Candidates,
           limit: int = MAX_ARTICLES
           ) -> tuple[list[StatuteHit], list[StatuteHit]]:
    """(articles that answer the question, all articles kept), best first.

    In order, up to the limit: articles judged to answer the question; for every issue its
    best-judged result unless clearly irrelevant, so a route or precondition the answer must
    cover is not left without a source (one run lost the enforcement route this way); the
    articles the understanding step named (the offence's own article next to the reduction
    rule); the rest by judgment."""
    by_id = {h.id: h for h, _ in scored}
    if all(probability is None for _, probability in scored):
        # Without a decision service, keep a source per issue, named articles and finally
        # the fused search ranking. An unavailable screener must not erase every candidate.
        issue_best = [top[0] for top in found.per_issue if top and top[0] in by_id]
        hinted = [h.id for h in found.hits if h.id in found.hinted and h.id in by_id]
        ids = list(dict.fromkeys([*issue_best, *hinted, *by_id]))[:limit]
        return [], [by_id[i] for i in ids]
    p_of = {h.id: (p or 0.0) for h, p in scored}
    answering = sorted((i for i in by_id if p_of[i] >= ANSWERS), key=lambda i: -p_of[i])
    # An issue's guaranteed source: the best-judged among all of its search results.
    # Taken from the issue's own top results first: the best-judged of all its results was
    # often an article another issue already brought (the notice-period article for the
    # severance-pay issue), which left that issue without its own source (law 1475 art. 14,
    # first in its search, judged 0.53).
    issue_best = [_issue_source(top, p_of) for top in found.per_issue]
    issue_best = [i for i in issue_best if i is not None and p_of[i] >= ISSUE_MIN]
    # A named article from memory can carry a wrong law number; one judged clearly
    # unrelated is dropped.
    hinted = [i for i in found.hinted if i in by_id and p_of[i] >= HINT_MIN]
    rest = sorted((i for i in by_id if p_of[i] >= RELEVANT), key=lambda i: -p_of[i])
    ids = list(dict.fromkeys([*answering, *issue_best, *hinted, *rest]))[:limit]
    kept = [by_id[i] for i in ids]
    return [h for h in kept if p_of[h.id] >= ANSWERS], kept


def _issue_source(top: list[int], p_of: dict[int, float]) -> int | None:
    judged = [i for i in top if i in p_of]
    own = [i for i in judged[:ISSUE_TOP] if p_of[i] >= ISSUE_MIN]
    pool = own or judged
    return max(pool, key=lambda i: p_of[i], default=None)


async def siblings(db: asyncpg.Pool, kept: list[StatuteHit]) -> list[StatuteHit]:
    """The lettered continuations of kept articles: a procedure runs over 269, 269/a ..."""
    have = {h.id for h in kept}
    out: list[StatuteHit] = []
    async with db.acquire() as conn:
        for h in kept:
            for s in await procedure_siblings(conn, h):
                if s.id not in have and len(out) < MAX_SIBLINGS:
                    have.add(s.id)
                    out.append(s)
    return out


async def nearby(db: asyncpg.Pool, ask: str, kept: list[StatuteHit], judged: set[int],
                 usage: llm.Usage) -> list[StatuteHit]:
    """Articles next to the best kept ones that are judged relevant too. A code keeps related
    rules side by side, and the one that answers can use other words than the lawyer: the
    partition rule (civil code art. 699, "sharing") was not found by any search for
    "dissolution of co-ownership" while art. 696 three articles before it was."""
    have = {h.id for h in kept} | judged
    near: dict[int, StatuteHit] = {}
    async with db.acquire() as conn:
        for h in kept[:NEIGHBOUR_OF]:
            for n in await neighbours(conn, h.law_number, h.label, NEIGHBOUR_SPAN):
                if n.id not in have:
                    near.setdefault(n.id, n)
    if not near:
        return []
    screened = await screen(ask, list(near.values()), usage, NEEDED)
    good = sorted((s for s in screened if (s.p_answers or 0) >= RELEVANT),
                  key=lambda s: -(s.p_answers or 0))
    return [s.hit for s in good[:MAX_NEIGHBOURS]]


async def _issue_coverage(found: Candidates, kept: list[StatuteHit],
                          ask: str, u: Understanding, usage: llm.Usage
                          ) -> tuple[list[tuple[str, str]], list[StatuteHit]]:
    """Check candidate text against each material issue, separately from overall relevance."""
    by_id = {h.id: h for h in found.hits}
    kept_ids = {h.id for h in kept}

    async def assess(issue: tuple[str, str], ranked: list[int]) -> StatuteHit | None:
        prioritised = sorted(ranked[:ISSUE_TOP], key=lambda i: i not in kept_ids)
        hits = [by_id[i] for i in prioritised[:ISSUE_CHECK_ARTICLES]]
        name, phrase = issue
        verdicts = await screen(f"Material issue: {name} ({phrase})\n{ask}",
                                hits, usage, DIRECT_RULE)
        return next((verdict.hit for verdict in verdicts if verdict.answers), None)

    checked = await asyncio.gather(*(assess(issue, ranked)
                                     for issue, ranked in zip(u.issues, found.per_issue,
                                                              strict=True)))
    gaps = [issue for issue, hit in zip(u.issues, checked, strict=True) if hit is None]
    return gaps, [hit for hit in checked if hit is not None]


async def _statute_sources(db: asyncpg.Pool, finder: SourceFinder, question: str,
                           ask: str, u: Understanding, usage: llm.Usage, progress,
                           power: Power) -> Research:
    started = monotonic()
    progress("search", "active")
    required_refs = eids_contract_articles(question)
    found = await candidates(db, question, u)
    required: list[StatuteHit] = []
    if required_refs:
        async with db.acquire() as conn:
            for law, label in required_refs:
                if (article := await get_article(conn, law, label)) is not None:
                    required.append(article)
    candidates_done = monotonic()
    hits = found.hits
    progress("search", "done", count=len(hits))
    progress("screen", "active")
    screened = await screen(ask, hits, usage, NEEDED)
    answering, kept = select([(s.hit, s.p_answers) for s in screened], found,
                             power.max_articles)

    screen_done = monotonic()

    async def adjacent(kept: list[StatuteHit]) -> list[StatuteHit]:
        nearby_hits = []
        if answering:
            try:
                async with asyncio.timeout(NEARBY_BUDGET_S):
                    nearby_hits = await nearby(db, ask, kept, {h.id for h in hits}, usage)
            except TimeoutError:
                pass
        return nearby_hits + await siblings(db, [*kept, *nearby_hits])

    async def references() -> list[Followed]:
        try:
            async with asyncio.timeout(REFERENCE_BUDGET_S):
                return await follow_references(db, ask, answering, usage)
        except TimeoutError:
            return []

    public_hints = [hint for hint in found.missing_hints if hint[0] not in u.nonpublic_numbers]
    async with asyncio.TaskGroup() as group:
        links = group.create_task(references())
        gaps, issue_hits = await _issue_coverage(found, kept, ask, u, usage)
        kept_by_id = {hit.id: hit for hit in [*required, *issue_hits, *kept]}
        kept = list(kept_by_id.values())[:power.max_articles]
        screening_end = monotonic()
        progress("screen", "done", count=len(kept))
        progress("references", "active")
        # A complete local set covers the listing and contract rules for this consultation.
        # Other topics keep the normal budget when any named provision is missing.
        budget_s = None
        if power.name != "deep" and u.task in {"consultation", "review"}:
            if required_refs and len(required) == len(required_refs) and not u.case_law_query:
                budget_s = EIDS_CONTRACT_RECOVERY_S
            elif not public_hints and answering:
                budget_s = SUPPLEMENTAL_RECOVERY_S
        recovery = group.create_task(recover(
            finder, public_hints, gaps, ask, usage, blocked_numbers=u.nonpublic_numbers,
            known_laws=[law for law, _ in u.statute_hints],
            budget_s=budget_s))
        neighbours_found = group.create_task(adjacent(kept))

    public, discovery_status = recovery.result()
    keep_recovered_laws(public)
    followed = links.result()
    kept += neighbours_found.result()
    progress("references", "done", count=len(followed) + len(public))
    sources = [finder.article_source(h) for h in kept]
    existing = {(h.statute_id, h.label) for h in kept} | {
        (f.hit.statute_id, f.hit.label) for f in followed}
    sources += [p.source(finder) for p in public
                if (p.statute.statute_id, p.article.label) not in existing]
    sources += [finder.article_source(
        f.hit, (finder.article_source(f.by).evidence.citation, f.sentence.strip())) for f in followed]
    return Research(sources, {
        "candidates": len(hits), "local_coverage_gaps": [name for name, _ in gaps],
        "statute_stages_s": {
            "candidates": round(candidates_done - started, 3),
            "screen": round(screen_done - candidates_done, 3),
            "issue_coverage": round(screening_end - screen_done, 3),
            "references_and_recovery": round(monotonic() - screening_end, 3),
        },
        "official_statute_recovery": discovery_status,
        "supplemental_recovery_budget_s": budget_s,
        "live_statutes": [f"{p.statute.number}/{p.article.label}" for p in public],
        "answering": [f"{h.law_number}/{h.label}" for h in answering],
        "kept": [f"{h.law_number}/{h.label}" for h in kept],
        "referenced": [f"{f.hit.law_number}/{f.hit.label}" for f in followed]})


async def _decision_sources(finder: SourceFinder, query: str, ask: str, u: Understanding,
                            usage: llm.Usage, progress, power: Power) -> list[Source]:
    asked_for_cases = u.task == "search"
    drafting = u.task == "drafting"
    progress("caselaw", "active")
    sources = await finder.decisions_for(
        query, ask, usage,
        keep=max(SEARCH_DECISIONS if asked_for_cases else 0, power.keep_decisions),
        live_limit=max(SEARCH_LIVE if asked_for_cases else 0, power.live_decisions),
        precedents=asked_for_cases or drafting,
        supplemental=not (asked_for_cases or drafting or power.always_decisions),
        alternative=u.case_law_alternative,
        requirements=tuple(u.case_law_requirements),
        include_related=not drafting,
        issue_queries=tuple(phrase or name for name, phrase in u.issues),
        area=u.area)
    progress("caselaw", "done", count=len(sources))
    return sources


async def research(db: asyncpg.Pool, finder: SourceFinder, question: str, u: Understanding,
                   usage: llm.Usage, progress, power: Power = POWERS["balanced"]) -> Research:
    """Run statute and decision research concurrently, with one decision pass per answer."""
    ask = screening_question(question, u)
    query = u.case_law_query or u.characterisation
    fast_petition = u.task == "drafting" and power.name == "fast"
    search_decisions = bool(query) and not fast_petition and bool(
        u.case_law_query or u.case_law_requirements or u.task in {"drafting", "consultation"}
        or power.always_decisions)

    timings: dict[str, float] = {}

    async def statute_work() -> Research:
        started = monotonic()
        found = await _statute_sources(db, finder, question, ask, u, usage, progress, power)
        timings["statutes"] = round(monotonic() - started, 2)
        return found

    async def decision_work() -> list[Source]:
        started = monotonic()
        sources = await _decision_sources(finder, query, ask, u, usage, progress, power)
        timings["decisions"] = round(monotonic() - started, 2)
        return sources

    async with asyncio.TaskGroup() as group:
        statutes = group.create_task(statute_work())
        cases = group.create_task(decision_work()) if search_decisions else None

    found = statutes.result()
    precedents = cases.result() if cases else []
    unique: dict[str, Source] = {}
    for source in [*found.sources, *precedents]:
        unique.setdefault(source.evidence.key, source)
    found.sources = list(unique.values())
    found.trace.update(research_stages_s=timings, decisions=len(precedents),
                       direct_decisions=sum(s.case_match == "direct" for s in precedents),
                       case_law_searched=search_decisions)
    return found
