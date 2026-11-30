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
from legal_api.agent.windows import relevance, terms, window
from legal_api.config import get_settings
from legal_api.corpus.statutes import ParsedArticle, persist_law, split_articles
from legal_api.grounding.normalize import tr_fold
from legal_api.prompts import prompt
from legal_api.retrieval.statutes import StatuteHit
from legal_api.sources.bedesten_statutes import parse_article_label
from legal_api.sources.gateway import SourceError
from legal_api.sources.gazette import is_gazette_ref
from legal_api.sources.types import Article, StatuteRef
from legal_api.workspace.public import official_url, public_query

RECOVERY_BUDGET_S = 20
NAMED_PRIORITY_S = 10
DISCOVERY_PLAN_S = 6
CONTENTS_BUDGET_S = 6
MAX_CONTENTS_CHARS = 18_000
MAX_CONTENTS_ARTICLES = 5
MAX_NAMED = 3
MAX_TOPICS = 2
MAX_TOPIC_ARTICLES = 3
MAX_INSTRUMENT_ISSUES = 4
NAMED_RELEVANCE = 0.60
SCOPED_RELEVANCE = 0.72
MAX_SOURCES = 6
MAX_STATUTE_CHARS = 2_000_000
MAX_PERSISTED = 2         # recovered laws kept in the local index per answer
LAW_NUMBER = re.compile(r"[1-9][0-9]{2,4}")
_NUMBER_AND_TITLE = re.compile(r"([1-9][0-9]{2,4})\s+sayılı\s+(.+)", re.IGNORECASE)
_TITLE_ACCENTS = str.maketrans("âîû", "aiu")
DIRECT_RULE = INSTRUCTIONS + (
    " The candidate must actually state the legal rule for the named issue and regimen. "
    "A heading, definition alone, or reference that delegates the material rule is insufficient."
)
_persist_tasks: set[asyncio.Task] = set()   # keeps background law-indexing tasks alive


def pending_persistence() -> set[asyncio.Task]:
    """Law-indexing tasks still running in the background for this process."""
    return set(_persist_tasks)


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
        status = (f"Official Gazette first publication (issue {self.statute.gazette_no})"
                  if is_gazette_ref(self.statute) else "Official consolidated edition (live source)")
        return Source(evidence, article_document(self.hit(0)), source_status=status)


def _official_ref(ref: StatuteRef) -> bool:
    if not (ref.statute_id and ref.title and official_url(ref.url)):
        return False
    if is_gazette_ref(ref):
        return True
    url = urlsplit(ref.url)
    return ((url.hostname or "").removeprefix("www.") == "mevzuat.gov.tr"
            and url.path.lower() == "/mevzuat"
            and parse_qs(url.query.lower()).get("mevzuatno") == [ref.number])


async def _read(finder: SourceFinder, ref: StatuteRef) -> list[Provision]:
    if is_gazette_ref(ref):
        text = await finder.gazette_text(ref)
    else:
        text = await finder.live_statutes.statute_text(ref)
    if len(text) > MAX_STATUTE_CHARS:
        return []
    return [Provision(ref, article) for article in await asyncio.to_thread(split_articles, text)]


def _public_title(title: str) -> str:
    words = public_query(title).split()
    return " ".join(words[:10]) if len(words) >= 2 else ""


def _title_words(title: str) -> list[str]:
    return re.findall(r"[^\W_]+", tr_fold(title).translate(_TITLE_ACCENTS))


def _number_and_title(law: str) -> tuple[str, str]:
    if LAW_NUMBER.fullmatch(law):
        return law, ""
    match = _NUMBER_AND_TITLE.fullmatch(law)
    return match.groups() if match else ("", law)


def _lookup_key(law: str) -> str:
    number, title = _number_and_title(law)
    return number or " ".join(_title_words(title))


def _can_search(law: str, blocked_numbers: set[str]) -> bool:
    number, title = _number_and_title(law)
    return number not in blocked_numbers if number else (
        len(title) <= 500 and len(_title_words(title)) >= 2
    )


async def _named(finder: SourceFinder, law: str) -> list[Provision]:
    number, title = _number_and_title(law)
    registered = await finder.registry_instrument(title, number)
    publication = registered if registered and is_gazette_ref(registered) else None
    try:
        if (registered and publication is None and _official_ref(registered)
                and (provisions := await _read(finder, registered))):
            return provisions
    except (SourceError, ValueError):
        pass
    if publication and publication.kind == "KANUN" and not number:
        number = publication.number
    official_title = publication.title if publication and _official_ref(publication) else ""
    try:
        if number:
            _, refs = await finder.live_statutes.search(number=number, size=5)
            expected = _title_words(title)
            ref = next((r for r in refs if r.number == number and _official_ref(r)
                        and (_title_words(r.title) == expected if expected else r.kind == "KANUN")),
                       None)
        elif safe := official_title or _public_title(title):
            expected = _title_words(title)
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
            ref = None
        if ref is not None and (provisions := await _read(finder, ref)):
            return provisions
    except (SourceError, ValueError):
        pass
    if publication and _official_ref(publication):
        try:
            return await _read(finder, publication)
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


async def _select_contents(provisions: list[Provision], issues: list[tuple[str, str]],
                           question: str, usage: llm.Usage) -> list[Provision]:
    contents = "\n".join(
        f"{p.article.label} | {p.article.section} | {p.article.heading or p.article.text[:160]}"
        for p in provisions)
    labels = await _suggest(
        "select_statute_articles", "statute_contents", "articles", {
            "instrument": provisions[0].statute.title,
            "question": question,
            "issues": issues,
            "contents": window(contents, [question, *(phrase for _, phrase in issues)],
                               MAX_CONTENTS_CHARS),
        }, CONTENTS_BUDGET_S, usage)
    by_label = {p.article.label: p for p in provisions}
    return [by_label[label] for label in dict.fromkeys(labels)
            if label in by_label][:MAX_CONTENTS_ARTICLES]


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
        ranked = _ranked(remaining, terms(phrase) | terms(name) | terms(question))
        passages = await _verified(f"Material issue: {name} ({phrase})\n{question}",
                                   ranked, usage, DIRECT_RULE, SCOPED_RELEVANCE)
        additional.extend(passages[:1])

    async def check_contents() -> None:
        # Legal headings can name exceptions and procedures in language neither the user's
        # facts nor a short search phrase repeats. The selector sees the available headings,
        # then the reviewer judges the published passages themselves.
        selected = await _select_contents(remaining, issues, question, usage)
        additional[:0] = await _verified(question, selected, usage, NEEDED, SCOPED_RELEVANCE)

    checks = [check_issue(name, phrase) for name, phrase in issues[:MAX_INSTRUMENT_ISSUES]]
    if issues and len(remaining) > MAX_TOPIC_ARTICLES:
        checks.append(check_contents())
    await asyncio.gather(*checks)


async def _suggest(template: str, purpose: str, field: str, content: dict,
                   timeout: float, usage: llm.Usage) -> list[str]:
    schema = {"type": "object",
              "properties": {field: {"type": "array", "items": {"type": "string"}}},
              "required": [field], "additionalProperties": False}
    try:
        async with asyncio.timeout(timeout):
            response = await llm.create(
                "cheap", usage, purpose, max_tokens=700, system=prompt(template),
                messages=[{"role": "user", "content": json.dumps(content, ensure_ascii=False)}],
                output_config={"effort": "low", "format": {"type": "json_schema", "schema": schema}},
            )
        text = next((block.text for block in response.content if block.type == "text"), "{}")
        data = json.loads(text)
        suggestions = data.get(field, []) if isinstance(data, dict) else []
        if not isinstance(suggestions, list):
            return []
        return [item.strip() for item in suggestions if isinstance(item, str)]
    except (TimeoutError, ValueError, anthropic.APIError, httpx.HTTPError):
        return []


async def _plan_titles(issues: list[tuple[str, str]], known: list[str],
                       usage: llm.Usage) -> list[str]:
    return await _suggest(
        "discover_statutes", "statute_discovery", "instruments",
        {"issues": issues, "already_planned": known}, DISCOVERY_PLAN_S, usage)


async def _find_planned_titles(finder: SourceFinder, issues: list[tuple[str, str]], known: list[str],
                               limit: int, blocked_numbers: set[str], question: str,
                               usage: llm.Usage, additional: list[Provision]) -> None:
    extra = await _plan_titles(issues, known, usage)
    unique = {_lookup_key(law) for law in known}
    names = []
    for law in extra:
        canonical = _lookup_key(law)
        if canonical not in unique and _can_search(law, blocked_numbers):
            unique.add(canonical)
            names.append(law)
    await asyncio.gather(*(_named_for_question(
        finder, law, [], issues, question, usage, [], additional)
        for law in names[:limit]))


def keep_recovered_laws(provisions: list[Provision]) -> None:
    """Keep the recovered laws in the local index, in the background: the next question on
    the same topic finds them by the local search, without the live fetch, its rate limit
    and its screening cost. Regulations (no public law number) are left to the live
    fallback as before."""
    if get_settings().protected_data:
        return
    numbers = list(dict.fromkeys(
        provision.statute.number for provision in provisions
        if provision.statute.kind == "KANUN" and LAW_NUMBER.fullmatch(provision.statute.number)
        and not is_gazette_ref(provision.statute)))
    for number in numbers[:MAX_PERSISTED]:
        task = asyncio.create_task(persist_law(number))
        _persist_tasks.add(task)
        task.add_done_callback(_persist_tasks.discard)


async def recover(finder: SourceFinder, hints: list[tuple[str, str]],
                  issues: list[tuple[str, str]], question: str, usage: llm.Usage, *,
                  blocked_numbers: set[str] | None = None, known_laws: list[str] | None = None,
                  budget_s: float | None = None
                  ) -> tuple[list[Provision], str]:
    if get_settings().protected_data:
        return [], "disabled"
    blocked = blocked_numbers or set()
    grouped: dict[tuple[str, tuple[str, ...]], tuple[str, list[str]]] = {}
    for law, article in hints:
        label = parse_article_label(article)
        if (label is not None or issues) and _can_search(law, blocked):
            number, title = _number_and_title(law)
            _, labels = grouped.setdefault((number, tuple(_title_words(title))), (law, []))
            if label is not None:
                labels.append(label[2])
    named = list(grouped.values())[:MAX_NAMED]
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
            finder, issues, known, MAX_NAMED - len(named), blocked,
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
    budget = RECOVERY_BUDGET_S if budget_s is None else budget_s
    try:
        _, pending = await asyncio.wait(jobs, timeout=budget)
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
