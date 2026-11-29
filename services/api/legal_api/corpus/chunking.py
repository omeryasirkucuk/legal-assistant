"""Split decision texts into paragraph-aligned chunks that keep their character offsets.

Offsets let the grounding layer map a retrieved chunk back to the exact span of the
original decision text, which is what quotes are verified against.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from legal_api.grounding.normalize import tr_fold

TARGET_CHARS = 1200
MAX_CHARS = 2000

# A paragraph runs from a non-space to the last non-space before a blank line or the end;
# trailing spaces on the line must not hide the boundary.
_PARAGRAPH = re.compile(r"\S(?:.*?\S)?(?=[ \t]*(?:\n[ \t]*\n|\s*\Z))", re.DOTALL)
_SENTENCE_END = re.compile(r"(?<=[.;:])\s+")


@dataclass(frozen=True)
class Chunk:
    ordinal: int
    start: int
    text: str


def _paragraph_spans(text: str) -> list[tuple[int, int]]:
    return [(m.start(), m.end()) for m in _PARAGRAPH.finditer(text)]


def _split_long(text: str, start: int, end: int) -> list[tuple[int, int]]:
    """Break an over-long paragraph at sentence ends, falling back to a hard cut."""
    spans: list[tuple[int, int]] = []
    cursor = start
    while end - cursor > MAX_CHARS:
        window = text[cursor:cursor + MAX_CHARS]
        cuts = [m.start() for m in _SENTENCE_END.finditer(window) if m.start() >= TARGET_CHARS // 2]
        cut = cursor + (cuts[-1] if cuts else MAX_CHARS)
        spans.append((cursor, cut))
        cursor = cut
        while cursor < end and text[cursor].isspace():
            cursor += 1
    if cursor < end:
        spans.append((cursor, end))
    return spans


def chunk_text(text: str) -> list[Chunk]:
    pieces: list[tuple[int, int]] = []
    for start, end in _paragraph_spans(text):
        pieces.extend(_split_long(text, start, end) if end - start > MAX_CHARS else [(start, end)])

    chunks: list[Chunk] = []
    group_start: int | None = None
    group_end = 0
    for start, end in pieces:
        if group_start is not None and end - group_start > TARGET_CHARS:
            chunks.append(Chunk(len(chunks), group_start, text[group_start:group_end]))
            group_start = None
        if group_start is None:
            group_start = start
        group_end = end
    if group_start is not None:
        chunks.append(Chunk(len(chunks), group_start, text[group_start:group_end]))
    return chunks


# Newer decisions use section headings; older decisions often have only narrative markers.
# Match labels in place so the original citation offsets remain usable.
_SECTION_HEADING = re.compile(
    r"^[ \t]*(?:(?:[IVX]+|\d+|[A-ZÇĞİÖŞÜ])[.)][ \t]+)?"
    r"(?P<label>ilk derece mahkemesi kararı|bölge adliye mahkemesi kararı|"
    r"uyuşmazlık hakem heyeti kararı|temyiz sebepleri|istinaf sebepleri|"
    r"başvuru|dava|cevap|gerekçe ve sonuç|(?:hukuki )?değerlendirme(?: ve gerekçe)?|"
    r"gerekçe|karar|hüküm|sonuç)(?=[ \t]*[:\n]|[ \t]+(?-i:[A-ZÇĞİÖŞÜ])|$)",
    re.IGNORECASE | re.MULTILINE,
)
_DISSENT = re.compile(
    r"^[ \t]*(?:karşı[ \t]+(?:oy|görüş)(?:[ \t]+(?:yazısı|gerekçesi))?"
    r"|muhalefet[ \t]+şerhi|ayrışık[ \t]+oy)[ \t]*(?:[:.]|$)",
    re.IGNORECASE | re.MULTILINE,
)
_PARTY_OR_LOWER_COURT = {
    "ilk derece mahkemesi kararı", "bölge adliye mahkemesi kararı",
    "uyuşmazlık hakem heyeti kararı", "temyiz sebepleri", "istinaf sebepleri",
    "başvuru", "dava", "cevap", "gerekçe ve sonuç",
}
_COURT_REASONING = re.compile(
    r"\bsomut olay(?:da|ın)?\b|\bgerekçemiz\b|\bbu nedenlerle\b|"
    r"\b(?:bozmayı|onanması) gerekt", re.IGNORECASE,
)


def majority_text(text: str) -> str:
    dissent = _DISSENT.search(text)
    return text[:dissent.start()].rstrip() if dissent else text


def section_weights(text: str, chunks: list[Chunk]) -> list[float]:
    """Prefer the deciding court's reasoning, then its disposition, on a small scale."""
    headings = iter(_SECTION_HEADING.finditer(text))
    heading = next(headings, None)
    label = ""
    weights = []
    for chunk in chunks:
        # A heading near the end belongs to the following passage.
        boundary = chunk.start + min(len(chunk.text) // 2, 180)
        while heading is not None and heading.start() < boundary:
            label = tr_fold(heading["label"])
            heading = next(headings, None)
        if label in _PARTY_OR_LOWER_COURT:
            weights.append(-0.34)
        elif label in {"karar", "hüküm", "sonuç"}:
            weights.append(0.12)
        elif _COURT_REASONING.search(chunk.text):
            weights.append(0.31)
        elif label:
            weights.append(0.18)
        else:
            weights.append(0.0)
    return weights
