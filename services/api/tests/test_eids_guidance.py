import pytest

from legal_api.agent.sources import eids_guidance
from legal_api.grounding.evidence import EvidenceLedger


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
