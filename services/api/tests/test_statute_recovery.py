import asyncio
from types import SimpleNamespace

import pytest

from legal_api import llm
from legal_api.agent import research, statute_recovery
from legal_api.agent.screen import Screened
from legal_api.agent.sources import SourceFinder
from legal_api.agent.understand import Understanding
from legal_api.agent.windows import window
from legal_api.corpus.statutes import ParsedArticle
from legal_api.evaluation.golden import _passed
from legal_api.grounding.evidence import EvidenceLedger
from legal_api.sources.gateway import SourceError
from legal_api.sources.types import StatuteRef


@pytest.fixture(autouse=True)
def disable_discovery_model(monkeypatch):
    async def none(*_args):
        return []

    monkeypatch.setattr(statute_recovery, "_plan_titles", none)


def _reference(number, title, kind="KANUN", statute_type=1):
    return StatuteRef(
        f"id-{number}", number, title, kind, None,
        f"https://www.mevzuat.gov.tr/mevzuat?MevzuatNo={number}"
        f"&MevzuatTur={statute_type}&MevzuatTertip=5",
    )


class Official:
    def __init__(self, responses):
        self.calls = []
        self.responses = responses

    async def search(self, *, number=None, title=None, phrase=None, size):
        query = number or title or phrase
        self.calls.append(("search", query))
        response = self.responses.get(query)
        if isinstance(response, Exception):
            raise response
        if response is None:
            return 0, []
        return 1, [response[0]]

    async def statute_text(self, ref):
        self.calls.append(("read", ref.number))
        return next(pair[1] for pair in self.responses.values()
                    if isinstance(pair, tuple) and pair[0] == ref)


def _finder(adapter):
    finder = SourceFinder(EvidenceLedger(), None, None)
    finder.live_statutes = adapter
    return finder


async def _approved(_question, hits, _usage, _instructions):
    return [Screened(hit, 0.76) for hit in hits]


async def test_recovery_matches_exact_unindexed_law_and_official_regulation(monkeypatch):
    monkeypatch.setattr(statute_recovery, "get_settings",
                        lambda: SimpleNamespace(protected_data=False))
    monkeypatch.setattr(statute_recovery, "screen", _approved)
    regulation = "İşyerlerinde İş Sağlığı ve Güvenliği Yönetmeliği"
    official = Official({
        "4982": (_reference("4982", "BİLGİ EDİNME HAKKI KANUNU"),
                 "Başvuru\nMADDE 11 – Kurum, başvuruyu bu maddede yazılı süre içinde yanıtlar."),
        "işyerlerinde iş sağlığı ve güvenliği yönetmeliği":
            (_reference("201811296", regulation, "YONETMELIK", 3),
             "Yükümlülük\nMADDE 7 – İşveren çalışanlara gerekli bilgileri verir."),
    })
    finder = _finder(official)
    found, status = await statute_recovery.recover(
        finder, [("4982", "11"), ("4982", "11/a"), (regulation, "7")], [],
        "Bilgi edinme ve işyerinde bildirim", llm.Usage())
    assert status == "recovered"
    assert [(p.statute.number, p.article.label) for p in found] == [("4982", "11"), ("201811296", "7")]
    law, regulation = [p.source(finder).evidence for p in found]
    assert law.citation.startswith("4982 sayılı")
    assert regulation.kind == "article" and regulation.text.startswith("MADDE 7")
    assert regulation.citation == "İşyerlerinde İş Sağlığı ve Güvenliği Yönetmeliği, m. 7"
    assert "MevzuatNo=201811296" in regulation.url
    short_registry = _reference("39647", "Çevresel Etki Değerlendirmesi Yönetmeliği", "KKY", 7)
    item = statute_recovery.Provision(short_registry, found[1].article).source(finder).evidence
    assert item.citation == "Çevresel Etki Değerlendirmesi Yönetmeliği, m. 7"
    assert "MevzuatNo=39647" in item.url


async def test_named_instrument_can_cover_another_issue_without_a_second_fetch(monkeypatch):
    monkeypatch.setattr(statute_recovery, "get_settings",
                        lambda: SimpleNamespace(protected_data=False))

    async def screen(question, hits, usage, instructions):
        return [Screened(hit, 0.78 if "Material issue" in question else 0.76) for hit in hits]

    monkeypatch.setattr(statute_recovery, "screen", screen)
    official = Official({
        "4982": (_reference("4982", "BİLGİ EDİNME HAKKI KANUNU"),
                 ("MADDE 11 – Başvuruya cevap verilir.\n"
                 "İtiraz usulü\nMADDE 13 – İtiraz usulü bu maddede yazılıdır.")),
    })
    found, status = await statute_recovery.recover(
        _finder(official), [("4982", "11")], [("İtiraz usulü", "itiraz usulü")],
        "Başvurunun cevabı ve itiraz", llm.Usage())
    assert status == "recovered"
    assert [p.article.label for p in found] == ["11", "13"]
    assert official.calls.count(("read", "4982")) == 1


async def test_official_title_match_does_not_admit_an_unrelated_article(monkeypatch):
    monkeypatch.setattr(statute_recovery, "get_settings",
                        lambda: SimpleNamespace(protected_data=False))

    async def screen(question, hits, usage, instructions):
        return [Screened(hit, 0.21) for hit in hits]

    monkeypatch.setattr(statute_recovery, "screen", screen)
    title = "Çevresel Etki Değerlendirmesi Yönetmeliği"
    official = Official({
        "çevresel etki değerlendirmesi yönetmeliği": (
            _reference("39647", title, "KKY", 7), "MADDE 1 – Yönetmeliğin amacı belirtilir."),
    })
    found, status = await statute_recovery.recover(
        _finder(official), [(title, "1")], [], "Yatırıma başlama süresi", llm.Usage())
    assert found == [] and status == "no_verified_provisions"
    assert ("read", "39647") in official.calls


async def test_topic_only_sends_public_terms_and_requires_positive_support(monkeypatch):
    monkeypatch.setattr(statute_recovery, "get_settings",
                        lambda: SimpleNamespace(protected_data=False))

    async def screen(question, hits, usage, instructions):
        assert "Sahtead Kandem" in question  # available only to the internal decision model
        return [Screened(hit, 0.25) for hit in hits]

    monkeypatch.setattr(statute_recovery, "screen", screen)
    official = Official({"çevresel etki değerlendirmesi": (
        _reference("39647", "Çevresel Etki Değerlendirmesi Yönetmeliği", "KKY", 7),
        "MADDE 14 – Çevresel etki değerlendirmesi hakkında bu madde uygulanır.",
    )})
    found, status = await statute_recovery.recover(
        _finder(official), [],
        [("İzin", "çevresel etki değerlendirmesi Sahtead Kandem 5544567")],
        "Sahtead Kandem dosyasına ne uygulanır?", llm.Usage())
    assert found == [] and status == "no_verified_provisions"
    assert official.calls == [("search", "çevresel etki değerlendirmesi"), ("read", "39647")]


async def test_protected_mode_avoids_all_external_recovery(monkeypatch):
    monkeypatch.setattr(statute_recovery, "get_settings",
                        lambda: SimpleNamespace(protected_data=True))
    official = Official({})
    finder = _finder(official)
    assert await statute_recovery.exact_source(finder, "4982", "11") is None
    assert await statute_recovery.recover(
        finder, [("4982", "11")], [], "Bilgi edinme", llm.Usage()) == ([], "disabled")
    assert official.calls == []


async def test_gap_planner_adds_a_verified_title_without_an_article_hint(monkeypatch):
    monkeypatch.setattr(statute_recovery, "get_settings",
                        lambda: SimpleNamespace(protected_data=False))
    title = "Çevresel Etki Değerlendirmesi Yönetmeliği"

    async def plan(issues, known, usage):
        assert issues == [("İzin sonucu", "iznin geri alınması")]
        return ["4982", title]  # The number belongs to the private case, so it is blocked.

    async def screen(question, hits, usage, instructions):
        return [Screened(hit, 0.97) for hit in hits]

    monkeypatch.setattr(statute_recovery, "_plan_titles", plan)
    monkeypatch.setattr(statute_recovery, "screen", screen)
    official = Official({
        "çevresel etki değerlendirmesi yönetmeliği":
            (_reference("39647", title, "KKY", 7),
             "Yetkili kurum\nMADDE 14 – İzin maddede belirtilen koşullarda geri alınır."),
    })
    found, status = await statute_recovery.recover(
        _finder(official), [], [("İzin sonucu", "iznin geri alınması")],
        "Belirtilen izin hangi durumda geri alınır?", llm.Usage(), blocked_numbers={"4982"})
    assert [p.article.label for p in found] == ["14"] and status == "recovered"
    assert ("search", "4982") not in official.calls


async def test_upstream_failure_and_timeout_preserve_completed_provisions(monkeypatch):
    monkeypatch.setattr(statute_recovery, "get_settings",
                        lambda: SimpleNamespace(protected_data=False))
    monkeypatch.setattr(statute_recovery, "screen", _approved)
    monkeypatch.setattr(statute_recovery, "RECOVERY_BUDGET_S", 0.02)
    official = Official({
        "4982": (_reference("4982", "Bilgi Edinme Hakkı Kanunu"), "MADDE 11 – Başvuru yapılır."),
        "3218": SourceError("source unavailable"),
    })
    original = official.search

    async def slow(**kwargs):
        if kwargs.get("number") == "4054":
            await asyncio.sleep(1)
        return await original(**kwargs)

    monkeypatch.setattr(official, "search", slow)
    found, status = await statute_recovery.recover(
        _finder(official), [("4982", "11"), ("3218", "1"), ("4054", "3")], [],
        "Başvuru", llm.Usage())
    assert [p.statute.number for p in found] == ["4982"]
    assert status == "partial"


async def test_issue_coverage_distinguishes_local_rule_from_general_relevance(monkeypatch):
    ref = _reference("4982", "Bilgi Edinme Hakkı Kanunu")
    hit = statute_recovery.Provision(
        ref, ParsedArticle("main", "11", "Başvuru", "MADDE 11 – Başvuru yapılır.")).hit(1)

    async def screen(question, hits, usage, instructions):
        return [Screened(h, 0.99 if "başvuru" in question else 0.2) for h in hits]

    monkeypatch.setattr(research, "screen", screen)
    u = Understanding(issues=[("Süre", "kuruma başvuru süresi"), ("İtiraz", "itiraz mercii")])
    assert await research._issue_coverage(
        research.Candidates([hit], {1}, [[1], [1]]), [hit], "Bilgi edinme", u, llm.Usage()
    ) == ([("İtiraz", "itiraz mercii")], [hit])


def test_long_article_window_keeps_late_exception_verbatim():
    intro = "Madde 2 – Başvuru hakkı. "
    exception = "İstisnai başvuru süreleri orman ruhsatının askıya alınmasıyla başlar."
    text = intro + ("Genel idari hükümler sıralanır. " * 1200) + exception
    view = window(text, ["orman ruhsatının askıya alınmasıyla başvuru süreleri"], 4000)
    assert len(view) <= 4000
    assert view.startswith(intro)
    assert exception in view


def test_golden_gate_requires_real_coverage_and_checks_expected_outcome():
    m = {"expect": "answer", "answer": "Bir cevap", "covered": [True],
         "flagged": 0, "flagged_sentences": [], "cited": 1}
    assert _passed(m)
    assert not _passed({**m, "covered": []})
    assert not _passed({**m, "cited": 0})
    assert _passed({**m, "expect": "abstain", "cited": 0})
    assert not _passed({**m, "expect": "unrecognized"})
