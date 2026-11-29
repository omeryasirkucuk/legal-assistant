"""Title listings and verbatim first publications from the official Gazette archive."""

from __future__ import annotations

import asyncio
import re
from datetime import date, datetime, time
from io import BytesIO
from urllib.parse import urljoin, urlsplit

from pypdf import PdfReader
from pypdf.errors import PdfReadError

from legal_api.grounding.normalize import tr_fold
from legal_api.sources.bedesten_statutes import InstrumentRecord
from legal_api.sources.gateway import Gateway, SourceError
from legal_api.sources.text import html_to_text, strip_tags_inline
from legal_api.sources.types import StatuteRef

BASE = "https://www.resmigazete.gov.tr"
SOURCE = "Resmî Gazete"
PREFIX = "gazette:"
_MAX_DOCUMENT_BYTES = 8_000_000
_MAX_PDF_PAGES = 120

_ISSUE_NUMBER = re.compile(r"(\d{4,6}) sayılı resm[iî] gazete")
_PARAGRAPH = re.compile(r"<p\b[^>]*>(.*?)(?:</p>|(?=<p\b))", re.IGNORECASE | re.DOTALL)
_LINK = re.compile(r'<a\b[^>]*\bhref=["\']([^"\']+)["\'][^>]*>(.*?)</a>',
                   re.IGNORECASE | re.DOTALL)
_DOCUMENT = re.compile(r"/eskiler/\d{4}/\d{2}/(\d{8}(?:M\d+)?-\d+\.(?:htm|pdf))")
_SECTION = {
    "kanun": "KANUN",
    "kanunlar": "KANUN",
    "kanun hükmünde kararname": "KHK",
    "kanun hükmünde kararnameler": "KHK",
    "cumhurbaşkanlığı kararnamesi": "CB_KARARNAME",
    "cumhurbaşkanlığı kararnameleri": "CB_KARARNAME",
    "cumhurbaşkanı kararnameleri": "CB_KARARNAME",
    "cumhurbaşkanı kararı": "CB_KARAR",
    "cumhurbaşkanı kararları": "CB_KARAR",
    "cumhurbaşkanlığı genelgesi": "CB_GENELGE",
    "cumhurbaşkanlığı genelgeleri": "CB_GENELGE",
    "tüzük": "TUZUK",
    "tüzükler": "TUZUK",
    "yönetmelik": "YONETMELIK",
    "yönetmelikler": "YONETMELIK",
    "tebliğ": "TEBLIG",
    "tebliğler": "TEBLIG",
    "kurul kararları": "KURUL_KARAR",
    "genelge": "GENELGE",
    "genelgeler": "GENELGE",
}
_LAW_TITLE = re.compile(r"^(\d{3,6})\s+(.+)$")
_TRAILING_NUMBER = re.compile(
    r"\s*\((?:karar(?:name)? (?:sayısı|numarası)|tebliğ no|sayı)\s*:\s*(\d+)\)\s*$",
    re.IGNORECASE,
)


def _decode(body: bytes) -> str:
    try:
        return body.decode("utf-8")
    except UnicodeDecodeError:
        return body.decode("cp1254", errors="replace")


def _official_archive_path(url: str) -> str:
    parsed = urlsplit(url)
    if (parsed.scheme == "https" and parsed.netloc in {"www.resmigazete.gov.tr", "resmigazete.gov.tr"}
            and not parsed.query and not parsed.fragment):
        return parsed.path
    return ""


def is_gazette_ref(ref: StatuteRef) -> bool:
    path = _official_archive_path(ref.url)
    match = _DOCUMENT.fullmatch(path)
    if match is None or not ref.gazette_no or not ref.title:
        return False
    filename = match[1]
    return (ref.statute_id == PREFIX + filename
            and path.startswith(f"/eskiler/{filename[:4]}/{filename[4:6]}/"))


def parse_issue(raw: str, day: date, issue_url: str) -> list[InstrumentRecord]:
    header = _ISSUE_NUMBER.search(tr_fold(strip_tags_inline(raw[:16_000])))
    if header is None:
        raise SourceError(f"{SOURCE}: issue number missing for {day}")
    gazette_no = header[1]
    kind = ""
    entries = {}
    for block in _PARAGRAPH.findall(raw):
        heading = tr_fold(strip_tags_inline(block))
        if heading.endswith(" bölümü"):
            kind = ""
        if heading in _SECTION:
            kind = _SECTION[heading]
        if not kind:
            continue
        for href, label in _LINK.findall(block):
            title = strip_tags_inline(label).lstrip("–—- ").strip()
            if not title:
                continue
            url = urljoin(issue_url, href)
            path = _official_archive_path(url)
            match = _DOCUMENT.fullmatch(path)
            if match is None or not match[1].startswith(day.strftime("%Y%m%d")):
                continue
            number = ""
            if kind == "KANUN" and (law := _LAW_TITLE.fullmatch(title)):
                number, title = law.groups()
            elif number_match := _TRAILING_NUMBER.search(title):
                number = number_match[1]
                title = title[:number_match.start()].rstrip()
            ref = StatuteRef(PREFIX + match[1], number, title, kind, gazette_no, url)
            if is_gazette_ref(ref):
                entries[ref.statute_id] = InstrumentRecord(ref, day, datetime.combine(day, time.min))
    return list(entries.values())


async def gazette_titles(gateway: Gateway, day: date) -> list[InstrumentRecord]:
    issue_url = f"{BASE}/eskiler/{day:%Y/%m/%Y%m%d}.htm"
    try:
        response = await gateway.request("GET", issue_url, source=SOURCE, expect="html",
                                         max_bytes=1_000_000)
    except SourceError as exc:
        if "returned HTTP 404" in str(exc):
            return []
        raise
    raw = _decode(response.content)
    result = parse_issue(raw, day, issue_url)
    prefix = f"/eskiler/{day:%Y/%m/%Y%m%d}"
    supplements = {}
    for href, _ in _LINK.findall(raw):
        candidate = urljoin(issue_url, href)
        if re.fullmatch(re.escape(prefix) + r"M\d+\.htm", _official_archive_path(candidate)):
            supplements[candidate] = None
    for url in supplements:
        response = await gateway.request("GET", url, source=SOURCE, expect="html",
                                         max_bytes=1_000_000)
        result.extend(parse_issue(_decode(response.content), day, url))
    return result


def _pdf_text(raw: bytes) -> str:
    try:
        pdf = PdfReader(BytesIO(raw))
        if len(pdf.pages) > _MAX_PDF_PAGES:
            raise SourceError(f"{SOURCE}: publication exceeds page limit")
        return "\n".join(page.extract_text() or "" for page in pdf.pages)
    except (PdfReadError, ValueError) as exc:
        raise SourceError(f"{SOURCE}: publication cannot be read") from exc


def _title_words(text: str) -> str:
    return " ".join(re.findall(r"[^\W_]+", tr_fold(text).translate(str.maketrans("ıâîû", "iaiu"))))


async def first_publication(gateway: Gateway, ref: StatuteRef) -> str:
    if not is_gazette_ref(ref):
        raise SourceError(f"{SOURCE}: unexpected publication link")
    response = await gateway.request("GET", ref.url, source=SOURCE, expect="document",
                                     max_bytes=_MAX_DOCUMENT_BYTES)
    if response.content.startswith(b"%PDF-"):
        text = await asyncio.to_thread(_pdf_text, response.content)
    else:
        text = html_to_text(_decode(response.content))
    if _title_words(ref.title) not in _title_words(text[:6_000]):
        raise SourceError(f"{SOURCE}: publication title did not match")
    if ref.kind == "KANUN" and ref.number:
        header = _title_words(text[:6_000])
        if f"kanun no {ref.number} " not in f"{header} ":
            raise SourceError(f"{SOURCE}: publication number did not match")
    return text
