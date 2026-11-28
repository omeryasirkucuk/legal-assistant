"""Passages from long sources, preserving source order and the exact words for citations."""

from __future__ import annotations

import re

from legal_api.grounding.normalize import tr_fold

_WORD = re.compile(r"[^\W\d_]{4,}")
_STOPWORDS = {"madde", "maddeye", "sayılı", "kadar", "sonra", "olarak", "birlikte",
              "hangi", "göre", "veya"}
_CUT = re.compile(r"\n|(?<=[.;:])\s+")


def terms(text: str) -> set[str]:
    return set(_WORD.findall(tr_fold(text))) - _STOPWORDS


def relevance(text: str, keywords: set[str]) -> int:
    return len(keywords & terms(text))


def window(text: str, queries: list[str], limit: int) -> str:
    """Keep the opening and the most relevant later passages in reading order."""
    if len(text) <= limit:
        return text
    keywords = set().union(*(terms(query) for query in queries))
    chunk_size = min(1600, limit // 4)
    boundaries = [0, *(match.end() for match in _CUT.finditer(text)), len(text)]
    chunks = []
    start = 0
    for boundary in boundaries[1:]:
        if boundary - start <= chunk_size:
            continue
        if boundary - start > 2 * chunk_size:
            chunks.extend(text[cut:min(cut + chunk_size, boundary)]
                          for cut in range(start, boundary, chunk_size))
        else:
            chunks.append(text[start:boundary])
        start = boundary
    if start < len(text):
        chunks.append(text[start:])
    selected = {0}
    remaining = limit - len(chunks[0])
    omission = "\n[... geçiş ...]\n"
    scores = [relevance(chunk, keywords) for chunk in chunks]
    # An adjacent chunk can contain an exception whose wording differs from the question.
    order = sorted(range(1, len(chunks)),
                   key=lambda i: (-scores[i], -max(scores[i - 1:i + 2]), i))
    for i in order:
        size = len(chunks[i]) + len(omission)
        if size <= remaining:
            selected.add(i)
            remaining -= size
    output = chunks[0]
    previous = 0
    for i in sorted(selected - {0}):
        output += ("" if i == previous + 1 else omission) + chunks[i]
        previous = i
    return output
