from contextlib import asynccontextmanager
from datetime import UTC, datetime

import pytest

from legal_api import llm
from legal_api.agent import research
from legal_api.agent.power import POWERS
from legal_api.agent.sources import (
    EIDS_CONTRACT_ARTICLES,
    SourceFinder,
    eids_contract_articles,
    eids_guidance,
)
from legal_api.agent.understand import Understanding
from legal_api.grounding.evidence import EvidenceLedger
from legal_api.retrieval.statutes import StatuteHit


@pytest.mark.parametrize("question", [
    "EİDS'te taşınmaz ilanı yayınlama izni iptal edilirse mevcut ilana ne olur?",
    "E-devlet üzerinden emlakçının ilan yetkisini geri alırsam ne olur?",
])
def test_eids_revocation_has_official_guidance(question):
    ledger = EvidenceLedger()
    source = eids_guidance(question, ledger)

    assert source is not None
    assert source.evidence.kind == "official"
    assert source.evidence.url.startswith("https://afyon.ticaret.gov.tr/")
    assert "ilan yayından kalkmayacak" in source.document
    assert list(ledger) == [source.evidence]


@pytest.mark.parametrize("question", [
    "E-devlet üzerinden ihaleye ilişkin ilanı iptal edebilir miyim?",
    "Emekli aylığı başvurumu e-devletten iptal edebilir miyim?",
    "EİDS ile taşınmaz ilanı yayınlamak için ne gerekir?",
])
def test_unrelated_requests_do_not_get_eids_revocation_guidance(question):
    ledger = EvidenceLedger()
    assert eids_guidance(question, ledger) is None
    assert len(ledger) == 0


@pytest.mark.parametrize("question", [
    "E-Devlet ilan iznini iptal edeceğiz. Emlakçının tek yetki sözleşmesi ne olur?",
    "EİDS ilan yetkisini geri alınca yazılı yetkilendirme sözleşmesi sona erer mi?",
])
def test_eids_contract_questions_get_regulation_and_simsarlik_provisions(question):
    assert eids_contract_articles(question) == EIDS_CONTRACT_ARTICLES
    assert ("6098", "512") in eids_contract_articles(question)
    assert ("R24645", "15") in eids_contract_articles(question)


def test_listing_only_does_not_expand_to_an_exclusive_agency_contract():
    assert eids_contract_articles("EİDS ilan iznini iptal etsem mevcut ilana ne olur?") == ()


@pytest.mark.parametrize(("power", "missing", "expected_budget"), [
    ("balanced", None, 4),
    ("balanced", ("6098", "512"), None),
    ("deep", None, None),
])
async def test_eids_research_keeps_local_rules_and_only_caps_a_complete_set(
        monkeypatch, power, missing, expected_budget):
    articles = {
        ref: StatuteHit(i, ref[0], "Test law", ref[0], ref[1], "", "Text", "",
                        datetime.now(UTC))
        for i, ref in enumerate(EIDS_CONTRACT_ARTICLES, 1) if ref != missing
    }

    class Pool:
        @asynccontextmanager
        async def acquire(self):
            yield None

    async def get_article(_conn, law, label):
        return articles.get((law, label))

    async def candidates(*_args):
        return research.Candidates([], set(), [])

    async def siblings(*_args):
        return []

    async def recover(*_args, budget_s, **_kwargs):
        assert budget_s == expected_budget
        return [], "not_needed"

    for name, replacement in (("get_article", get_article), ("candidates", candidates),
                              ("siblings", siblings), ("recover", recover)):
        monkeypatch.setattr(research, name, replacement)
    db = Pool()
    finder = SourceFinder(EvidenceLedger(), db, None)
    question = "EİDS ilan yetkisini iptal edersem tek yetki sözleşmesi sona erer mi?"
    found = await research._statute_sources(
        db, finder, question, question, Understanding(task="consultation"),
        llm.Usage(), lambda *_args, **_kwargs: None, POWERS[power])
    assert found.trace["kept"] == ["/".join(ref) for ref in articles]
    assert found.trace["supplemental_recovery_budget_s"] == expected_budget
