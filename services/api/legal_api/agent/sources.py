"""Finding the sources for one sub-question, and registering them as evidence.

Every source is returned as (evidence, document text): the evidence holds the full text and
the citation shown to the user; the document text is what the model reads and cites from
(an article's text, or the relevant passage of a decision).
"""

from __future__ import annotations

import re
from dataclasses import dataclass

import asyncpg

from legal_api import llm
from legal_api.agent.case_law import Match, case_passages
from legal_api.grounding.evidence import Evidence, EvidenceLedger
from legal_api.grounding.normalize import tr_fold
from legal_api.locale import message
from legal_api.retrieval.instruments import find_instrument
from legal_api.retrieval.statutes import StatuteHit, get_article, neighbours, search_statutes
from legal_api.sources.bedesten_decisions import BedestenDecisions
from legal_api.sources.bedesten_statutes import BedestenStatutes
from legal_api.sources.gateway import Gateway, SourceError
from legal_api.sources.gazette import first_publication
from legal_api.sources.types import Article, StatuteRef

SEARCHED_ARTICLES = 4


@dataclass(frozen=True)
class Source:
    evidence: Evidence
    document: str
    case_match: Match | None = None
    source_status: str = ""


EIDS_CONTRACT_ARTICLES = (("R24645", "14"), ("R24645", "15"), ("R24645", "20"),
                          ("6098", "512"), ("6098", "520"), ("6098", "521"))


def _eids_revocation(text: str) -> bool:
    eids = re.search(r"\beids\b", text)
    listing = re.search(r"\bilan", text)
    revocation = re.search(r"\b(iptal|geri al|kaldir)", text)
    property_portal = (re.search(r"\be[- ]?devlet\w*", text)
                       and re.search(r"\b(emlak|tasinmaz|konut|ev\b)", text))
    return bool(listing and revocation and (eids or property_portal))


def eids_contract_articles(question: str) -> tuple[tuple[str, str], ...]:
    text = tr_fold(question).replace("ı", "i")
    if _eids_revocation(text) and re.search(
            r"\b(tek yetki|yetkilendirme s[oö]zle[sş]me|simsarlik)", text):
        return EIDS_CONTRACT_ARTICLES
    return ()


def eids_guidance(question: str, ledger: EvidenceLedger) -> Source | None:
    """The Ministry's published explanation of what revoking a listing permission does."""
    if not _eids_revocation(tr_fold(question).replace("ı", "i")):
        return None
    excerpt = message("official_guidance", "eids_text")
    evidence = ledger.add_record(
        source_id="ticaret:eids:ilan-izni-iptali", kind="official",
        citation=message("official_guidance", "eids_citation"), text=excerpt,
        url="https://afyon.ticaret.gov.tr/haberler/elektronik-ilan-dogrulama-sistemi-eids-nedir-nasil-kullanilir",
    )
    return Source(evidence, excerpt)


TITLE_PREFIX = "Article title: "


def article_document(hit: StatuteHit) -> str:
    """What a model reads for an article: where it sits in the law and its marginal title,
    then its text. The chapter decides the regime (the same "tenant's obligations" title
    exists for ordinary and for usufructuary leases)."""
    lines = []
    if hit.section:
        lines.append(f"Section: {hit.section}")
    if hit.heading:
        lines.append(f"{TITLE_PREFIX}{hit.heading}")
    return "\n".join([*lines, hit.text])


class SourceFinder:
    def __init__(self, ledger: EvidenceLedger, db: asyncpg.Pool, gateway: Gateway):
        self.ledger = ledger
        self._db = db
        self._gateway = gateway
        self.live_statutes = BedestenStatutes(gateway)
        self._decisions = BedestenDecisions(gateway)

    def article_source(self, hit: StatuteHit, referred: tuple[str, str] | None = None) -> Source:
        """`referred`: (citation, sentence) of the article whose reference brought this one,
        so the writer knows which of that article's words this one fills in (a payment period
        an enforcement article leaves to "the legal period" of a repealed code was left out
        while the article stating it was among the sources)."""
        # Regulations are indexed under registry keys ("R8182"), which are never law
        # numbers, so the citation layer cites them by official title, not number.
        kind = "KANUN" if hit.law_number.isdigit() else "YONETMELIK"
        statute = StatuteRef(hit.statute_id, hit.law_number, hit.law_title, kind, None,
                             hit.url)
        evidence = self.ledger.add_article(Article(statute, f"idx:{hit.id}", hit.label,
                                                   hit.text, hit.fetched_at.isoformat(),
                                                   hit.url))
        document = article_document(hit)
        if referred:
            document = (f"Referred to by {referred[0]}, in the sentence \"{referred[1]}\": this "
                        f"article states the rule that sentence points to (the current one where "
                        f"the law it names was repealed).\n{document}")
        return Source(evidence, document,
                      source_status=f"Local official edition fetched {hit.fetched_at.date()}")

    async def registry_instrument(self, title: str, number: str = "") -> StatuteRef | None:
        async with self._db.acquire() as conn:
            return await find_instrument(conn, title, number)

    async def gazette_text(self, ref: StatuteRef) -> str:
        return await first_publication(self._gateway, ref)

    async def article(self, law: str, label: str) -> Source | None:
        """One named article: from the local index, else live from the official service."""
        async with self._db.acquire() as conn:
            hit = await get_article(conn, law, label)
        if hit is not None:
            return self.article_source(hit)
        try:
            if law.strip().isdigit():
                _, refs = await self.live_statutes.search(number=law.strip(), size=5)
                refs.sort(key=lambda r: r.kind != "KANUN")
            else:
                _, refs = await self.live_statutes.search(title=law, size=5)
            found = await self.live_statutes.article(refs[0], label) if refs else None
        except (SourceError, ValueError):
            return None
        return Source(self.ledger.add_article(found), found.text) if found else None

    async def neighbours_of(self, law: str, label: str) -> list[Source]:
        async with self._db.acquire() as conn:
            hits = await neighbours(conn, law, label)
        return [self.article_source(h) for h in hits]

    async def articles_for(self, question: str, limit: int = SEARCHED_ARTICLES) -> list[Source]:
        async with self._db.acquire() as conn:
            hits = await search_statutes(conn, question, limit=limit)
        return [self.article_source(h) for h in hits]

    async def decisions_for(self, query: str, ask: str, usage: llm.Usage, keep: int = 2,
                            live_limit: int = 4, precedents: bool = False, *,
                            supplemental: bool = False, alternative: str = "",
                            requirements: tuple[str, ...] = (), include_related: bool = True,
                            issue_queries: tuple[str, ...] = (), area: str = "other"
                            ) -> list[Source]:
        """Decision passages that answer `ask`, from the local archive and live search."""
        async with self._db.acquire() as conn:
            passages = await case_passages(conn, self._decisions, query, ask, usage, keep,
                                           live_limit, precedents, supplemental=supplemental,
                                           alternative=alternative, requirements=requirements,
                                           include_related=include_related,
                                           issue_queries=issue_queries, area=area)
        sources = []
        for p in passages:
            if p.live is not None:
                evidence = self.ledger.add_decision_ref(p.live.ref, p.full_text)
            else:
                evidence = self.ledger.add_decision(**p.local, text=p.full_text)
            sources.append(Source(evidence, p.passage, p.match))
        return sources
