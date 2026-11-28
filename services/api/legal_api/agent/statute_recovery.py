"""Bounded fallback to the Ministry of Justice's consolidated legislation service."""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import parse_qs, urlsplit

import anthropic
import httpx

from legal_api import llm
from legal_api.agent.screen import ANSWERS, INSTRUCTIONS, NEEDED, screen
from legal_api.agent.sources import Source, SourceFinder, article_document
from legal_api.agent.windows import relevance, terms
from legal_api.config import get_settings
from legal_api.corpus.statutes import ParsedArticle, split_articles
from legal_api.grounding.normalize import tr_fold
from legal_api.prompts import prompt
from legal_api.retrieval.statutes import StatuteHit
from legal_api.sources.bedesten_statutes import parse_article_label
from legal_api.sources.gateway import SourceError
from legal_api.sources.types import Article, StatuteRef
from legal_api.workspace.public import official_url, public_query

RECOVERY_BUDGET_S = 20
NAMED_PRIORITY_S = 10
DISCOVERY_PLAN_S = 6
MAX_NAMED = 3
MAX_TOPICS = 2
MAX_TOPIC_ARTICLES = 3
MAX_INSTRUMENT_ISSUES = 4
NAMED_RELEVANCE = 0.60
SCOPED_RELEVANCE = 0.72
MAX_SOURCES = 6
MAX_STATUTE_CHARS = 2_000_000
LAW_NUMBER = re.compile(r"[1-9][0-9]{2,4}")
_TITLE_ACCENTS = str.maketrans("âîû", "aiu")
_PLAN_SCHEMA = {
    "type": "object",
    "properties": {"instruments": {"type": "array", "items": {"type": "string"}}},
    "required": ["instruments"],
    "additionalProperties": False,
}
DIRECT_RULE = INSTRUCTIONS + (
    " The candidate must actually state the legal rule for the named issue and regimen. "
    "A heading, definition alone, or reference that delegates the material rule is insufficient."
)


@dataclass(frozen=True)
class Provision:
    statute: StatuteRef
    article: ParsedArticle

    def hit(self, index: int) -> StatuteHit:
        return StatuteHit(
            index, self.statute.number, self.statute.title, self.statute.statute_id,
            self.article.label, self.article.heading, self.article.text, self.statute.url,
            datetime.now(UTC), section=self.article.section,
        )

    def source(self, finder: SourceFinder) -> Source:
        evidence = finder.ledger.add_article(Article(
            self.statute, f"live:{self.statute.statute_id}:{self.article.label}",
            self.article.label, self.article.text, None, self.statute.url,
        ))
        return Source(evidence, article_document(self.hit(0)),
                      source_status="Official consolidated edition (live source)")


def _official_ref(ref: StatuteRef) -> bool:
    if not (ref.statute_id and ref.title and official_url(ref.url)):
        return False
    url = urlsplit(ref.url)
    return ((url.hostname or "").removeprefix("www.") == "mevzuat.gov.tr"
            and url.path.lower() == "/mevzuat"
            and parse_qs(url.query.lower()).get("mevzuatno") == [ref.number])


async def _read(finder: SourceFinder, ref: StatuteRef) -> list[Provision]:
    text = await finder.live_statutes.statute_text(ref)
    if len(text) > MAX_STATUTE_CHARS:
        return []
    return [Provision(ref, article) for article in await asyncio.to_thread(split_articles, text)]


def _public_title(title: str) -> str:
    words = public_query(title).split()
    return " ".join(words[:10]) if len(words) >= 2 else ""


def _title_words(title: str) -> list[str]:
    return re.findall(r"[^\W_]+", tr_fold(title).translate(_TITLE_ACCENTS))


async def _named(finder: SourceFinder, law: str) -> list[Provision]:
    try:
        if LAW_NUMBER.fullmatch(law):
            _, refs = await finder.live_statutes.search(number=law, size=5)
            matching = (r for r in refs if r.kind == "KANUN" and r.number == law)
            ref = next((ref for ref in matching if _official_ref(ref)), None)
        elif safe := _public_title(law):
            expected = _title_words(law)
            ref = None
            # Prefer official title lookup. The sanitized form may omit words from longer
            # titles, so try the consolidated-text index if the title index has no match.
            for criterion in ("title", "phrase"):
                _, refs = await finder.live_statutes.search(**{criterion: safe}, size=5)
                ref = next((r for r in refs if _title_words(r.title) == expected
                            and _official_ref(r)), None)
                if ref is not None:
                    break
        else:
            return []
        if ref is not None:
            return await _read(finder, ref)
    except (SourceError, ValueError):
        pass
    return []


async def exact_source(finder: SourceFinder, law: str, label: str) -> Source | None:
    if get_settings().protected_data or not LAW_NUMBER.fullmatch(law):
        return None
    try:
        async with asyncio.timeout(6):
            return next((p.source(finder) for p in await _named(finder, law)
                         if p.article.label == label), None)
    except TimeoutError:
        return None


async def _topic(finder: SourceFinder, phrase: str, ask: str,
                 usage: llm.Usage) -> list[Provision]:
    # The fixed vocabulary removes names, addresses, numbers and the raw case message.
    safe = _public_title(phrase)
    if not safe:
        return []
    try:
        _, refs = await finder.live_statutes.search(phrase=safe, size=4)
    except (SourceError, ValueError):
        return []
    keys = terms(safe)
    candidates = sorted((ref for ref in refs if _official_ref(ref)),
                        key=lambda ref: -relevance(ref.title, keys))
    keys = terms(phrase)
    for ref in candidates[:2]:
        try:
            provisions = await _read(finder, ref)
        except (SourceError, ValueError):
            continue
        if accepted := await _verified(ask, _ranked(provisions, keys), usage, DIRECT_RULE):
            return accepted
    return []


def _ranked(provisions: list[Provision], keys: set[str]) -> list[Provision]:
    ranked = sorted(provisions, key=lambda p: (
        -relevance(p.article.heading, keys), -relevance(p.article.text, keys),
        len(p.article.text)))
    return ranked[:MAX_TOPIC_ARTICLES]


async def _verified(ask: str, provisions: list[Provision], usage: llm.Usage,
                    instructions: str, threshold: float = ANSWERS) -> list[Provision]:
    if not provisions:
        return []
    verdicts = await screen(ask, [p.hit(i) for i, p in enumerate(provisions)], usage, instructions)
    return [provision for provision, verdict in zip(provisions, verdicts, strict=True)
            if verdict.p_answers is not None and verdict.p_answers >= threshold]


async def _named_for_question(finder: SourceFinder, law: str, labels: list[str],
                              issues: list[tuple[str, str]], question: str, usage: llm.Usage,
                              verified: list[Provision], additional: list[Provision]) -> None:
    provisions = await _named(finder, law)
    exact = [p for p in provisions if p.article.label in labels]
    # The exact official title or statute number and article label already match. Use
    # relevance here, and let the writer assess the applicability of the verified text.
    verified.extend(await _verified(question, exact, usage, NEEDED, NAMED_RELEVANCE))

    remaining = [p for p in provisions if p not in exact]

    async def check_issue(name: str, phrase: str) -> None:
        ranked = _ranked(remaining, terms(phrase) | terms(name))
        passages = await _verified(f"Material issue: {name} ({phrase})\n{question}",
                                   ranked, usage, DIRECT_RULE, SCOPED_RELEVANCE)
        additional.extend(passages[:1])

    # The body of this instrument is already available. Look for different rules that fill
    # the outstanding issues without another request to the official service.
    await asyncio.gather(*(check_issue(name, phrase)
                           for name, phrase in issues[:MAX_INSTRUMENT_ISSUES]))


async def _plan_titles(issues: list[tuple[str, str]], known: list[str],
                       usage: llm.Usage) -> list[str]:
    try:
        async with asyncio.timeout(DISCOVERY_PLAN_S):
            response = await llm.create(
                "cheap", usage, "statute_discovery", max_tokens=700,
                system=prompt("discover_statutes"),
                messages=[{"role": "user", "content": json.dumps(
                    {"issues": issues, "already_planned": known}, ensure_ascii=False)}],
                output_config={"effort": "low",
                               "format": {"type": "json_schema", "schema": _PLAN_SCHEMA}},
            )
        text = next((block.text for block in response.content if block.type == "text"), "{}")
        data = json.loads(text)
        titles = data.get("instruments", []) if isinstance(data, dict) else []
        if not isinstance(titles, list):
            return []
        return [name.strip() for name in titles if isinstance(name, str)]
    except (TimeoutError, ValueError, anthropic.APIError, httpx.HTTPError):
        return []


async def _find_planned_titles(finder: SourceFinder, issues: list[tuple[str, str]], known: list[str],
                               limit: int, blocked_numbers: set[str], question: str,
                               usage: llm.Usage, additional: list[Provision]) -> None:
    extra = await _plan_titles(issues, known, usage)
    unique = {tr_fold(law) for law in known}
    names = []
    for law in extra:
        canonical = tr_fold(law)
        if canonical not in unique and law not in blocked_numbers and (
                LAW_NUMBER.fullmatch(law) or _public_title(law)):
            unique.add(canonical)
            names.append(law)
    await asyncio.gather(*(_named_for_question(
        finder, law, [], issues, question, usage, [], additional)
        for law in names[:limit]))


async def recover(finder: SourceFinder, hints: list[tuple[str, str]],
                  issues: list[tuple[str, str]], question: str, usage: llm.Usage, *,
                  blocked_numbers: set[str] | None = None, known_laws: list[str] | None = None
                  ) -> tuple[list[Provision], str]:
    if get_settings().protected_data:
        return [], "disabled"
    grouped: dict[str, list[str]] = {}
    for law, article in hints:
        label = parse_article_label(article)
        if (label is not None or issues) and (LAW_NUMBER.fullmatch(law) or _public_title(law)):
            labels = grouped.setdefault(law, [])
            if label is not None:
                labels.append(label[2])
    named = list(grouped.items())[:MAX_NAMED]
    topics = [(name, phrase) for name, phrase in issues
              if _public_title(phrase)][:MAX_TOPICS]
    if not (named or issues):
        return [], "not_needed"
    primary = [[] for _ in named]
    supplemental = [[] for _ in named]
    named_jobs = [asyncio.create_task(_named_for_question(
        finder, law, labels, issues, question, usage, exact, additional))
        for (law, labels), exact, additional in zip(named, primary, supplemental, strict=True)]
    planned = []
    if issues and len(named) < MAX_NAMED:
        known = list(dict.fromkeys([*(known_laws or []), *(law for law, _ in named)]))
        named_jobs.append(asyncio.create_task(_find_planned_titles(
            finder, issues, known, MAX_NAMED - len(named), blocked_numbers or set(),
            question, usage, planned)))

    async def topic_after_named(name: str, phrase: str) -> list[Provision]:
        if named_jobs:
            # Bedesten serves both lookups on one rate-limited host. Reserve the first
            # requests for identified instruments before filling remaining broad gaps.
            await asyncio.wait(named_jobs, timeout=NAMED_PRIORITY_S)
        return await _topic(finder, phrase, f"{name}: {phrase}\n{question}", usage)

    topic_jobs = [asyncio.create_task(topic_after_named(name, phrase)) for name, phrase in topics]
    jobs = [*named_jobs, *topic_jobs]
    pending = set(jobs)
    try:
        _, pending = await asyncio.wait(jobs, timeout=RECOVERY_BUDGET_S)
    finally:
        for job in pending:
            job.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
    for job in named_jobs:
        if not job.cancelled():
            job.result()  # Propagate a programming error rather than treating it as a gap.
    topical = [job.result() for job in topic_jobs if not job.cancelled()]
    provisions = {}
    for group in [*primary, *supplemental, planned, *topical]:
        for provision in group:
            key = (provision.statute.statute_id, provision.article.label)
            provisions.setdefault(key, provision)
    status = "partial" if pending else "recovered" if provisions else "no_verified_provisions"
    return list(provisions.values())[:MAX_SOURCES], status
