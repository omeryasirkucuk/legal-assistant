"""Sync core laws and regulations into the local statute index (one row per article).

    uv run python -m legal_api.corpus.statutes [--laws 2004 6098 ...]
                                               [--regulations [REGISTRY_NO ...]]

Each instrument is fetched as one consolidated document (a single request), split at its
article headings, and replaced atomically, so a nightly run keeps the index current.
Lettered articles ("269/a"), additional ("ek") and temporary ("gecici") articles are kept
as their own rows, which is what lets search surface them.

Laws are stored under their public law number. Regulations (and the tariff that carries
the lawyer's minimum fees) have no public law number: they are stored under the registry
number of the official legislation service, prefixed with "R" ("R8182") so it can never be
mistaken for a law number. They share the tables, search, citation and exact-lookup
infrastructure with the laws.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime

import asyncpg
from pgvector.asyncpg import register_vector

from legal_api.corpus.ingest import asyncpg_dsn
from legal_api.embeddings import embed_passages
from legal_api.grounding.normalize import tr_lower
from legal_api.locale import section_levels, statute_term
from legal_api.retrieval.references import name_match
from legal_api.sources import bedesten_statutes as bs
from legal_api.sources.gateway import Gateway, SourceBlocked

logger = logging.getLogger(__name__)

# Core laws a lawyer can ask about by topic: the codes used daily, plus the laws that cover
# the areas the codes do not (tax, social security, traffic, citizenship, data protection,
# intellectual property, public administration, finance, notary, mediation and more).
# Anything else is fetched on demand by the answer pipeline and kept (persist_law), so the
# index grows with the questions asked.
CORE_LAWS = [
    # Civil law and procedure.
    "2709", "4721", "6098", "6100", "2004", "6102", "5235", "2577", "2644", "3402",
    "634", "3194", "6306", "2872", "1512", "4686",
    # Criminal law.
    "5237", "5271", "5275", "3713",
    # Labour and social security.
    "4857", "7036", "6331", "4447", "5510",
    # The 1971 labour law: its art. 14 (severance pay) is still in force.
    "1475",
    # Consumer, commerce, finance and insurance.
    "6502", "2918", "5684", "4054", "5411", "6361", "6362", "6493",
    # Intellectual property, data and media.
    "5846", "6769", "6698", "5651",
    # Tax.
    "213", "193", "5520", "3065", "6183", "1319", "7338", "492",
    # Public law and administration.
    "657", "5393", "5216", "3071", "4982", "4734", "5901", "6458", "5253", "5737", "6701",
    # Practice.
    "1136", "6325", "7201",
]

# Core secondary legislation: the regulations, by-laws and tüzük that govern the procedural
# and practical questions the codes leave open (fees, mediation, expert evidence, service,
# court registry work, land registry, enforcement practice and more). Chosen for daily
# practice, not yearly cycles. Each entry: (registry number of the official legislation
# service, official title as the service records it). The one yearly instrument is the
# lawyer's minimum-fee tariff: fees questions are asked every week, so the current tariff
# stays in. Indexed under "R" + registry number (see the module docstring).
CORE_REGULATIONS = [
    # Fees, mediation and adli yardım.
    ("42687", "AVUKATLIK ASGARİ ÜCRET TARİFESİ GENEL HÜKÜMLER"),
    ("24638", "HUKUK UYUŞMAZLIKLARINDA ARABULUCULUK KANUNU YÖNETMELİĞİ"),
    ("5775", "TÜRKİYE BAROLAR BİRLİĞİ ADLİ YARDIM YÖNETMELİĞİ"),
    ("23823", "CEZA MUHAKEMESİNDE UZLAŞTIRMA YÖNETMELİĞİ"),
    ("23818", "BİLİRKİŞİLİK YÖNETMELİĞİ"),
    # Court registry work and service of process.
    ("23615", ("BÖLGE ADLİYE VE ADLÎ YARGI İLK DERECE MAHKEMELERİ İLE CUMHURİYET "
                "BAŞSAVCILIKLARI İDARÎ VE YAZI İŞLERİ HİZMETLERİNİN YÜRÜTÜLMESİNE DAİR "
                "YÖNETMELİK")),
    ("20899", ("BÖLGE İDARE MAHKEMELERİ, İDARE MAHKEMELERİ VE VERGİ MAHKEMELERİNİN İDARİ İŞLER "
                "İLE YAZI İŞLERİ HİZMETLERİNİN YÜRÜTÜLMESİ USUL VE ESASLARINA İLİŞKİN YÖNETMELİK")),
    ("39910", "DANIŞTAY YAZI İŞLERİ HİZMETLERİNİN YÜRÜTÜLMESİNE DAİR YÖNETMELİK"),
    ("15828", "TEBLİGAT KANUNUNUN UYGULANMASINA DAİR YÖNETMELİK"),
    ("29033", "ELEKTRONİK TEBLİGAT YÖNETMELİĞİ"),
    # Enforcement and execution.
    ("13307", "İCRA VE İFLAS KANUNUNUN TATBİKATINA DAİR NİZAMNAME"),
    ("31556", ("ABONELİK SÖZLEŞMESİNDEN KAYNAKLANAN PARA ALACAKLARINA İLİŞKİN TAKİBİN "
                "BAŞLATILMASI USULÜ HAKKINDA YÖNETMELİK")),
    # Criminal procedure and execution.
    ("39039", "DENETİMLİ SERBESTLİK HİZMETLERİ YÖNETMELİĞİ"),
    ("2324", ("CEZA İNFAZ KURUMLARININ YÖNETİMİ İLE CEZA VE GÜVENLİK TEDBİRLERİNİN İNFAZI "
             "HAKKINDA YÖNETMELİK")),
    # Land, cadastral and notary practice.
    ("24645", "TAŞINMAZ TİCARETİ HAKKINDA YÖNETMELİK"),
    ("20135150", "TAPU SİCİLİ TÜZÜĞÜ"),
    ("20035960", ("TÜRK MEDENİ KANUNUNUN VELAYET, VESAYET VE MİRAS HÜKÜMLERİNİN UYGULANMASINA "
                 "İLİŞKİN TÜZÜK")),
    ("12365", "TOPLU YAPILARDA KAT MÜLKİYETİ VE KAT İRTİFAKI TESİSİNE DAİR YÖNETMELİK"),
    ("5040", "NOTERLİK KANUNU YÖNETMELİĞİ"),
    ("23722", "PLANLI ALANLAR İMAR YÖNETMELİĞİ"),
    # Labour and occupational safety.
    ("16924", "İŞ SAĞLIĞI VE GÜVENLİĞİ HİZMETLERİ YÖNETMELİĞİ"),
    ("20857", ("İŞYERLERİNDE İŞVEREN VEYA İŞVEREN VEKİLİ TARAFINDAN YÜRÜTÜLECEK İŞ SAĞLIĞI VE "
               "GÜVENLİĞİ HİZMETLERİNE İLİŞKİN YÖNETMELİK")),
    ("18928", "YAPI İŞLERİNDE İŞ SAĞLIĞI VE GÜVENLİĞİ YÖNETMELİĞİ"),
    ("5447", "İŞ KANUNUNA İLİŞKİN ÇALIŞMA SÜRELERİ YÖNETMELİĞİ"),
    # Citizenship and traffic.
    ("2010139", "TÜRK VATANDAŞLIĞI KANUNUNUN UYGULANMASINA İLİŞKİN YÖNETMELİK"),
    ("8182", "KARAYOLLARI TRAFİK YÖNETMELİĞİ"),
    # Consumers and contracts.
    ("39730", "TÜKETİCİ HAKEM HEYETLERİ YÖNETMELİĞİ"),
    ("20237", "MESAFELİ SÖZLEŞMELER YÖNETMELİĞİ"),
    ("20495", "FİNANSAL HİZMETLERE İLİŞKİN MESAFELİ SÖZLEŞMELER YÖNETMELİĞİ"),
    ("20447", "TAKSİTLE SATIŞ SÖZLEŞMELERİ HAKKINDA YÖNETMELİK"),
    ("20480", "ABONELİK SÖZLEŞMELERİ YÖNETMELİĞİ"),
    ("20238", "ÖN ÖDEMELİ KONUT SATIŞLARI HAKKINDA YÖNETMELİK"),
    ("20442", "DEVRE TATİL VE UZUN SÜRELİ TATİL HİZMETİ SÖZLEŞMELERİ YÖNETMELİĞİ"),
    # Data protection.
    ("24038", ("KİŞİSEL VERİLERİN SİLİNMESİ, YOK EDİLMESİ VEYA ANONİM HALE GETİRİLMESİ "
              "HAKKINDA YÖNETMELİK")),
]

# The index key of a regulation: registry numbers can fall inside the public law-number
# range (the traffic regulation's registry number is 8182), so they carry a prefix that
# no law number can have.
REGULATION_PREFIX = "R"
REGULATION_KEY = re.compile(r"R[0-9]{1,10}")


def regulation_key(registry_no: str) -> str:
    return f"{REGULATION_PREFIX}{registry_no}"


@dataclass(frozen=True)
class ParsedArticle:
    kind: str
    label: str
    heading: str
    text: str
    section: str = ""


def _section_pattern() -> re.Pattern:
    """A division heading ("CHAPTER FOUR", the ordinal sometimes on its own line after
    conversion) and its title: the lines that follow, up to the next blank line."""
    levels = "|".join(re.escape(w) for w in section_levels())
    upper = "A-Z\u00c7\u011e\u0130\u00d6\u015e\u00dc\u00c2\u00ce\u00db"
    return re.compile(rf"(?m)^[ \t]*(?:[{upper}]+\s+){{1,2}}?(?P<level>{levels})[ \t]*\n"
                      rf"\s*(?P<title>(?:[^\n]*\S[^\n]*\n){{1,3}}?)[ \t]*\n")


def sections_at(document_text: str) -> list[tuple[int, str]]:
    """(position, section path) after every division heading, the path built from the
    innermost heading of each level seen so far (a new chapter resets deeper levels)."""
    levels = section_levels()
    current: dict[int, str] = {}
    out: list[tuple[int, str]] = []
    for m in _section_pattern().finditer(document_text):
        depth = levels.index(m.group("level"))
        current = {d: t for d, t in current.items() if d < depth}
        current[depth] = " ".join(m.group("title").split())
        out.append((m.end(), " > ".join(current[d] for d in sorted(current))))
    return out


def _heading_pattern() -> re.Pattern:
    article = statute_term("article")
    extra = "|".join(re.escape(statute_term(k)) for k in ("additional", "temporary"))
    # The dash after the label varies by instrument: hyphen, en dash, em dash, figure
    # dash (the court-registry regulation uses it) or minus.
    return re.compile(
        rf"(?im)^[ \t]*(?:(?P<kind>{extra})\s+)?{article}\s*"
        rf"(?P<label>\d+(?:\s*/\s*[^\W\d_])?)\s*[-–—‒−]")


def _clean(segment: str) -> str:
    text = re.sub(r"\s+", " ", segment).strip()
    return re.sub(r" (\(\d+\)) ", r"\n\1 ", text)


# Footnote marks at a line's end: "[41]", "[44][45]", or a bare number after the sentence's
# last character ("belirlenir.13").
_FOOTNOTES = re.compile(r"(?:(?:\s*\[\d+\])+|(?<=[.;)])\d{1,3})$")


def _marginal_title(before: str) -> str:
    """The article's marginal title: the short lines directly above its heading, which may
    wrap over a few lines. Stops at the previous article's sentence end."""
    lines: list[str] = []
    for line in reversed([ln.strip() for ln in before.rstrip().split("\n")]):
        if not line:
            if lines:
                continue
            continue
        # A sentence that ends in footnote marks ("...[41]", or a bare "...13") still
        # ends the previous article: the marks are dropped before looking at its last character.
        bare = _FOOTNOTES.sub("", line)
        if len(line) > 150 or bare.endswith((".", ")", ";")) or len(lines) == 3:
            break
        lines.insert(0, line)
    return " ".join(lines)


def split_articles(document_text: str) -> list[ParsedArticle]:
    """Split a consolidated law into articles. Later duplicates (articles of amending laws
    appended after the code itself) are dropped: the first occurrence is the code's own."""
    # The service's text uses CRLF line endings; patterns below work on lines. Zero-width
    # characters inside words are dropped (they reached answers as "\u200b").
    document_text = document_text.replace("\r\n", "\n").replace("\r", "\n")
    document_text = re.sub("[\u200b\u200c\u200d\ufeff]", "", document_text)
    heads = list(_heading_pattern().finditer(document_text))
    sections = sections_at(document_text)
    kinds = {tr_lower(statute_term("additional")): "additional",
             tr_lower(statute_term("temporary")): "temporary"}
    out: list[ParsedArticle] = []
    seen: set[tuple[str, str]] = set()
    for i, head in enumerate(heads):
        end = heads[i + 1].start() if i + 1 < len(heads) else len(document_text)
        kind = kinds.get(tr_lower(head.group("kind") or ""), "main")
        label = re.sub(r"\s+", "", tr_lower(head.group("label")))
        if kind != "main":
            label = f"{statute_term(kind)} {label}"
        if (kind, label) in seen:
            continue
        seen.add((kind, label))
        heading = _marginal_title(document_text[max(0, head.start() - 400):head.start()])
        body = _clean(document_text[head.start():end])
        # The next article's marginal title sits just above its heading; drop it from this one.
        nxt = heads[i + 1] if i + 1 < len(heads) else None
        if nxt:
            tail = _marginal_title(document_text[max(0, nxt.start() - 400):nxt.start()])
            if tail:
                body = body.removesuffix(_clean(tail)).rstrip()
        section = next((path for pos, path in reversed(sections) if pos <= head.start()), "")
        out.append(ParsedArticle(kind, label, heading, body, section))
    return out


async def fetch_law(statutes: bs.BedestenStatutes, number: str, *, kind: str | None = "KANUN",
                    expected_title: str = ""):
    """Fetch one instrument as (reference, articles). `kind="KANUN"` keeps the public law
    filter the index has always used. `kind=None` is for registry instruments: registry
    numbers are shared across instrument types (the traffic regulation's 8182 is also a
    presidential decision's number), so the exact number alone does not identify the
    document — the expected official title must match too."""
    _, refs = await statutes.search(number=number, size=10 if kind is None else 5)
    if kind:
        refs = [r for r in refs if r.kind == kind] or refs
    else:
        refs = [r for r in refs if r.number == number and r.kind != "MULGA"
                and name_match(expected_title, r.title)]
    if not refs:
        raise LookupError(f"{kind or 'registry instrument'} {number} not found")
    ref = refs[0]
    return ref, split_articles(await statutes.statute_text(ref))


def _regulation_split_ok(registry_no: str, articles: list[ParsedArticle]) -> None:
    """Guard against a consolidated text whose article headings do not follow the format
    the splitter expects: a mis-split regulation would index garbage rows. Raises
    ValueError on any anomaly; the sync skips that instrument and reports it."""
    if len(articles) < 2:
        raise ValueError(f"split into {len(articles)} articles")
    if any(not a.text.strip() for a in articles):
        raise ValueError("an article has no text")
    if sum(len(a.text) for a in articles) < 400:
        raise ValueError("split produced too little text")
    article = tr_lower(statute_term("article"))
    if not tr_lower(articles[0].text).startswith(article):
        raise ValueError("first article does not start at an article heading")


async def _store(conn: asyncpg.Connection, key: str, ref: bs.StatuteRef,
                 articles: list[ParsedArticle]) -> None:
    vectors = embed_passages([f"{a.section}\n{a.heading}\n{a.text}"[:2000] for a in articles])
    now = datetime.now(UTC)
    async with conn.transaction():
        await conn.execute("DELETE FROM statute_articles WHERE law_number = $1", key)
        await conn.copy_records_to_table(
            "statute_articles",
            columns=["law_number", "law_title", "statute_id", "kind", "label",
                     "position", "heading", "section", "text", "url", "fetched_at",
                     "embedding"],
            records=[(key, ref.title, ref.statute_id, a.kind, a.label, i, a.heading,
                      a.section, a.text, ref.url, now, v)
                     for i, (a, v) in enumerate(zip(articles, vectors, strict=True))])


async def index_law(conn: asyncpg.Connection, statutes: bs.BedestenStatutes,
                    number: str) -> bs.StatuteRef:
    """Fetch one law, embed its articles and replace its index rows atomically. Raises
    LookupError when the official service has no such law."""
    ref, articles = await fetch_law(statutes, number)
    if not articles:
        raise ValueError(f"law {number} returned no articles")
    await _store(conn, number, ref, articles)
    return ref


async def index_regulation(conn: asyncpg.Connection, statutes: bs.BedestenStatutes,
                           registry_no: str, expected_title: str) -> bs.StatuteRef:
    """Index one regulation under its registry key. Verifies that the fetched document is
    the expected one (registry number and official title) and that it split into proper
    articles; raises LookupError/ValueError otherwise."""
    ref, articles = await fetch_law(statutes, registry_no, kind=None,
                                    expected_title=expected_title)
    if name_match(expected_title, ref.title) is None:
        raise ValueError(f"registry {registry_no} is not {expected_title}: {ref.title}")
    _regulation_split_ok(registry_no, articles)
    await _store(conn, regulation_key(registry_no), ref, articles)
    return ref


_persist_lock = asyncio.Lock()
_persisting: set[str] = set()      # laws being indexed now; answers do not repeat the work


async def persist_law(number: str) -> None:
    """Index one law in the background on its own connection and gateway: the answer's
    pool and HTTP client are closed by the time this runs. A law recovered live during an
    answer is kept, so the next question on the same topic searches it locally instead of
    fetching the official service again. Never raises: on failure the live fallback stays
    as it was."""
    if not re.fullmatch(r"[1-9][0-9]{2,4}", number):
        return
    async with _persist_lock:
        if number in _persisting:
            return
        _persisting.add(number)
    gateway = Gateway(allow_requests=True)
    conn = None
    try:
        conn = await asyncpg.connect(asyncpg_dsn())
        await register_vector(conn)
        already = await conn.fetchrow(
            "SELECT 1 FROM statute_articles WHERE law_number = $1 LIMIT 1", number)
        if already is None:
            await index_law(conn, bs.BedestenStatutes(gateway), number)
    except Exception:   # background work must never disturb the answer
        logger.exception("keeping law %s in the index failed", number)
    finally:
        _persisting.discard(number)
        await gateway.aclose()
        if conn is not None:
            await conn.close()


async def sync_instruments(conn: asyncpg.Connection, statutes: bs.BedestenStatutes,
                           numbers: list[str],
                           regulations: list[tuple[str, str]]) -> list[str]:
    """Index the laws, then the regulations, in one rate-limit-tolerant pass. A law that
    cannot be fetched ends the run; a regulation that cannot be fetched or split is
    skipped and reported (it is extra value, not the index's backbone), and the remaining
    regulations continue. Returns the registry numbers that failed."""
    for number in numbers:
        # The official service rate-limits long batch runs. Wait out its cooldown once
        # and try the same law again; a second refusal ends the run.
        for attempt in (0, 1):
            try:
                ref = await index_law(conn, statutes, number)
                print(f"{number} {ref.title}: indexed", flush=True)
                break
            except SourceBlocked as blocked:
                if attempt:
                    raise
                print(f"{number}: service cooldown, waiting {blocked.retry_after:.0f}s",
                      flush=True)
                await asyncio.sleep(blocked.retry_after + 1.0)
    failed: list[str] = []
    blocked = False
    for registry_no, expected_title in regulations:
        if blocked:
            failed.append(registry_no)
            print(f"{regulation_key(registry_no)} {expected_title}: skipped "
                  f"(service still on cooldown)", flush=True)
            continue
        for attempt in (0, 1):
            try:
                ref = await index_regulation(conn, statutes, registry_no, expected_title)
                print(f"{regulation_key(registry_no)} {ref.title}: indexed", flush=True)
                break
            except SourceBlocked as cooldown:
                if attempt:
                    blocked = True
                    failed.append(registry_no)
                    print(f"{regulation_key(registry_no)}: service still on cooldown, "
                          f"stopping the regulation pass", flush=True)
                    break
                print(f"{registry_no}: service cooldown, waiting {cooldown.retry_after:.0f}s",
                      flush=True)
                await asyncio.sleep(cooldown.retry_after + 1.0)
            except (LookupError, ValueError) as exc:
                # A mis-split or missing regulation must not stop the others.
                failed.append(registry_no)
                print(f"{regulation_key(registry_no)} {expected_title}: FAILED ({exc})",
                      flush=True)
                break
    return failed


async def sync(numbers: list[str], regulations: list[tuple[str, str]] = ()) -> None:
    if not all(re.fullmatch(r"[0-9]{1,5}", number) for number in numbers):
        raise ValueError("statute sync accepts public law numbers only")
    if not all(re.fullmatch(r"[0-9]{1,10}", registry_no) for registry_no, _ in regulations):
        raise ValueError("regulation sync accepts registry numbers only")
    conn = await asyncpg.connect(asyncpg_dsn())
    await register_vector(conn)
    gateway = Gateway(allow_requests=True)
    statutes = bs.BedestenStatutes(gateway)
    try:
        failed = await sync_instruments(conn, statutes, numbers, regulations)
        if failed:
            print(f"regulations not indexed: {failed}", flush=True)
    finally:
        # Statute texts may have changed: cached research results are built on them.
        await conn.execute("DELETE FROM research_cache")
        await gateway.aclose()
        await conn.close()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--laws", nargs="*", default=None,
                        help="public law numbers to sync (default: core laws and regulations)")
    parser.add_argument("--regulations", nargs="*", default=None, metavar="REGISTRY_NO",
                        help="sync only the core regulations, or the given registry numbers")
    args = parser.parse_args()
    if args.regulations is not None:
        wanted = args.regulations or [registry_no for registry_no, _ in CORE_REGULATIONS]
        regulations = [entry for entry in CORE_REGULATIONS if entry[0] in set(wanted)]
        unknown = [no for no in wanted if no not in {e[0] for e in regulations}]
        if unknown:
            parser.error(f"not core regulations: {unknown}")
        asyncio.run(sync([], regulations))
    elif args.laws is None:
        asyncio.run(sync(CORE_LAWS, CORE_REGULATIONS))
    else:
        asyncio.run(sync(args.laws or CORE_LAWS))


if __name__ == "__main__":
    main()
