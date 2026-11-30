"""Answer standalone requests for the meaning of common statute abbreviations."""

from __future__ import annotations

import re
from functools import cache

from legal_api.grounding.normalize import tr_fold
from legal_api.locale import law_abbreviations, law_glossary

_ASCII = str.maketrans("çğıöşü", "cgiosu")
_DOCUMENT = r"(?:bir )?(?:dilekcede|sozlesmede|belgede|kararda|yazida)"
_DEFINITION = r"(?:ne demek|nedir|(?:kisaltmasinin )?acilimi (?:ne|nedir)|neyin kisaltmasi(?:dir)?)"
_REQUEST = re.compile(
    rf"""(?:{_DOCUMENT} )?["']?(?P<term>[a-z]+)\.?["']?(?:'n[iu]n)?"""
    rf"""(?: (?:{_DOCUMENT} )?(?:gordum[,;]? |yaziyor[,;]? )?{_DEFINITION}|\?)[.?!]*"""
)
# These retrieval aliases also stand for other instruments or ordinary words.
_AMBIGUOUS = {"BK", "MK", "AY", "İK", "TK", "HK"}


@cache
def _terms() -> dict[str, tuple[str, str]]:
    laws = law_glossary()["laws"]
    return {tr_fold(alias).translate(_ASCII): (alias, number)
            for alias, number in law_abbreviations().items()
            if alias.isalpha() and alias not in _AMBIGUOUS and number in laws}


def definition_reply(question: str) -> str | None:
    match = _REQUEST.fullmatch(tr_fold(question).translate(_ASCII))
    term = _terms().get(match["term"]) if match else None
    if term is None:
        return None
    abbreviation, number = term
    glossary = law_glossary()
    return glossary["reply"].format(
        abbreviation=abbreviation, number=number, **glossary["laws"][number],
    )
