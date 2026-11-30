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
    class Finder(SourceFinder):
        async def registry_instrument(self, _title, _number=""):
            return None

    finder = Finder(EvidenceLedger(), None, None)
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


@pytest.mark.parametrize("custom_budget", [False, True])
async def test_upstream_failure_and_timeout_preserve_completed_provisions(monkeypatch, custom_budget):
    monkeypatch.setattr(statute_recovery, "get_settings",
                        lambda: SimpleNamespace(protected_data=False))
    monkeypatch.setattr(statute_recovery, "screen", _approved)
    if not custom_budget:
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
        "Başvuru", llm.Usage(), budget_s=0.02 if custom_budget else None)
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


@pytest.mark.parametrize(("title", "number", "question", "heading", "label"), [
    ("Çevresel Etki Değerlendirmesi Yönetmeliği", "39647",
     "Projeye hiç başlanmadığında kararın akıbeti nedir?",
     "Çevresel etki değerlendirmesi kararının geçerliliği", "14"),
    ("Mesafeli Sözleşmeler Yönetmeliği", "20237",
     "Dış kutuyu açtım ama iç mühür duruyor. Ürünü geri verebilir miyim?",
     "Cayma hakkının istisnaları", "15"),
])
async def test_title_only_uses_official_contents_and_full_question(
        monkeypatch, title, number, question, heading, label):
    monkeypatch.setattr(statute_recovery, "get_settings",
                        lambda: SimpleNamespace(protected_data=False))

    async def suggest(template, purpose, field, content, timeout, usage):
        assert template == "select_statute_articles" and field == "articles"
        assert question == content["question"]
        assert heading in content["contents"]
        return [label, "9999"]

    async def screen(ask, hits, usage, instructions):
        return [Screened(hit, 0.82 if hit.label == label else 0.2) for hit in hits]

    monkeypatch.setattr(statute_recovery, "_suggest", suggest)
    monkeypatch.setattr(statute_recovery, "screen", screen)
    generic = "\n".join(f"MADDE {i} – Konunun durumu ve uygulama biçimi." for i in range(1, 7))
    official = Official({
        statute_recovery._public_title(title): (
            _reference(number, title, "KKY", 7),
            f"{generic}\n{heading}\nMADDE {label} – Uygulamada gözetilecek özel hüküm."),
    })
    found, status = await statute_recovery.recover(
        _finder(official), [(title, "")], [("Konunun durumu", "uygulama biçimi")],
        question, llm.Usage())
    assert status == "recovered"
    assert [p.article.label for p in found] == [label]


async def test_number_and_title_hints_match_publisher_and_keep_private_numbers_local(monkeypatch):
    monkeypatch.setattr(statute_recovery, "get_settings",
                        lambda: SimpleNamespace(protected_data=False))
    monkeypatch.setattr(statute_recovery, "screen", _approved)
    title = "Kişisel Verilerin Korunması Kanunu"
    wrong = "Gıda Kanunu"
    official = Official({
        "6698": (_reference("6698", title), "MADDE 13 – Veri sorumlusuna başvuru yapılır."),
        "4982": (_reference("4982", "Bilgi Edinme Hakkı Kanunu"), "MADDE 11 – Başvuru yapılır."),
    })
    found, _ = await statute_recovery.recover(
        _finder(official), [(f"6698 sayılı {wrong}", "13")], [], "Başvuru", llm.Usage())
    assert not found
    found, status = await statute_recovery.recover(
        _finder(official), [(f"6698 sayılı {title}", "13"),
                            ("4982 sayılı Bilgi Edinme Hakkı Kanunu", "11")], [],
        "Başvuru", llm.Usage(), blocked_numbers={"4982"})
    assert [(p.statute.number, p.article.label) for p in found] == [("6698", "13")]
    assert status == "recovered" and ("search", "4982") not in official.calls


async def test_recovered_public_laws_are_kept_in_the_background(monkeypatch):
    monkeypatch.setattr(statute_recovery, "get_settings",
                        lambda: SimpleNamespace(protected_data=False))
    kept = []

    async def persist(number):
        kept.append(number)

    monkeypatch.setattr(statute_recovery, "persist_law", persist)
    article = ParsedArticle("main", "11", "Başvuru", "Metin")
    statute_recovery.keep_recovered_laws([
        statute_recovery.Provision(_reference("4982", "BİLGİ EDİNME HAKKI KANUNU"), article),
        statute_recovery.Provision(_reference("4982", "BİLGİ EDİNME HAKKI KANUNU"), article),
        statute_recovery.Provision(
            _reference("201811296", "YÖNETMELİK", "YONETMELIK", 3), article),
        statute_recovery.Provision(_reference("2918", "KARAYOLLARI TRAFİK KANUNU"), article),
        statute_recovery.Provision(_reference("5901", "TÜRK VATANDAŞLIĞI KANUNU"), article),
    ])
    await asyncio.wait_for(asyncio.gather(*list(statute_recovery._persist_tasks)), 1)
    assert kept == ["4982", "2918"]   # laws only, once each, at most two per answer


def test_protected_mode_schedules_no_persistence(monkeypatch):
    from unittest.mock import AsyncMock

    monkeypatch.setattr(statute_recovery, "get_settings",
                        lambda: SimpleNamespace(protected_data=True))
    persist = AsyncMock()
    monkeypatch.setattr(statute_recovery, "persist_law", persist)
    statute_recovery.keep_recovered_laws([statute_recovery.Provision(
        _reference("4982", "BİLGİ EDİNME HAKKI KANUNU"),
        ParsedArticle("main", "11", "Başvuru", "Metin"))])
    persist.assert_not_called()


async def test_persist_law_guards_the_index(monkeypatch):
    from unittest.mock import AsyncMock

    from legal_api.corpus import statutes as corpus

    class DummyGateway:
        def __init__(self, *_args, **_kwargs):
            pass

        async def aclose(self):
            pass

    monkeypatch.setattr(corpus, "Gateway", DummyGateway)
    monkeypatch.setattr(corpus, "register_vector", AsyncMock())

    async def no_connection(*_args, **_kwargs):
        raise AssertionError("a registry number must not be fetched")

    monkeypatch.setattr(corpus.asyncpg, "connect", no_connection)
    await corpus.persist_law("201811296")     # registry numbers stay with the live fallback

    indexed = SimpleNamespace(fetchrow=AsyncMock(return_value=(1,)), close=AsyncMock())
    index_law = AsyncMock()
    monkeypatch.setattr(corpus.asyncpg, "connect", AsyncMock(return_value=indexed))
    monkeypatch.setattr(corpus, "index_law", index_law)
    await corpus.persist_law("4982")
    index_law.assert_not_awaited()            # already indexed: left alone

    monkeypatch.setattr(corpus.asyncpg, "connect", AsyncMock(side_effect=OSError("down")))
    await corpus.persist_law("4982")          # a background failure is swallowed


async def test_research_keeps_recovered_laws(monkeypatch):
    from unittest.mock import AsyncMock

    provision = statute_recovery.Provision(
        _reference("4982", "BİLGİ EDİNME HAKKI KANUNU"),
        ParsedArticle("main", "11", "Başvuru", "Metin"))
    monkeypatch.setattr(research, "candidates",
                        AsyncMock(return_value=research.Candidates([], set(), [])))
    monkeypatch.setattr(research, "screen", AsyncMock(return_value=[]))
    monkeypatch.setattr(research, "_issue_coverage", AsyncMock(return_value=([], [])))
    monkeypatch.setattr(research, "nearby", AsyncMock(return_value=[]))
    monkeypatch.setattr(research, "siblings", AsyncMock(return_value=[]))
    monkeypatch.setattr(research, "follow_references", AsyncMock(return_value=[]))
    monkeypatch.setattr(research, "recover",
                        AsyncMock(return_value=([provision], "recovered")))
    kept: list[str] = []
    monkeypatch.setattr(research, "keep_recovered_laws",
                        lambda provisions: kept.extend(p.statute.number for p in provisions))
    u = Understanding(task="lookup", issues=[("Başvuru süresi", "başvuru süresi")])
    found = await research._statute_sources(
        None, _finder(Official({})), "Başvuru süresi ne?", "Başvuru süresi ne?", u,
        llm.Usage(), lambda *_args, **_kwargs: None, research.POWERS["balanced"])
    assert kept == ["4982"]
    assert found.trace["live_statutes"] == ["4982/11"]


async def test_named_and_planned_instruments_use_local_registry_before_public_search(monkeypatch):
    title = "Mal Alımı İhaleleri Uygulama Yönetmeliği"
    ref = _reference("12917", title, "KKY", 7)
    official = Official({title: (ref, "Temel ilkeler\nMADDE 4 – İdare rekabeti sağlar.")})
    finder = _finder(official)

    async def registered(name, number):
        assert name == title and not number
        return ref

    async def plan(*_args):
        return [title]

    monkeypatch.setattr(finder, "registry_instrument", registered)
    monkeypatch.setattr(statute_recovery, "screen", _approved)
    monkeypatch.setattr(statute_recovery, "_plan_titles", plan)
    assert [p.article.label for p in await statute_recovery._named(finder, title)] == ["4"]
    found = []
    await statute_recovery._find_planned_titles(
        finder, [("Temel ilkeler", "ihale temel ilkeler")], [], 1, set(),
        "İhale öncesi rekabet", llm.Usage(), found,
    )
    assert [provision.article.label for provision in found] == ["4"]
    assert official.calls == [("read", "12917"), ("read", "12917")]


async def test_first_publication_is_a_labeled_fallback_after_consolidated_search(monkeypatch):
    title = "Türk Kızılay Kanunu"
    official = Official({})
    finder = _finder(official)
    published = StatuteRef(
        "gazette:20261128-1.htm", "7598", title, "KANUN", "33444",
        "https://www.resmigazete.gov.tr/eskiler/2026/11/20261128-1.htm",
    )

    async def registry(name, number):
        assert name == title and not number
        return published

    async def gazette(ref):
        assert ref == published
        return "Amaç\nMADDE 1 – Kanunun amacı insani yardımdır."

    monkeypatch.setattr(finder, "registry_instrument", registry)
    monkeypatch.setattr(finder, "gazette_text", gazette)
    provision, = await statute_recovery._named(finder, title)
    assert official.calls
    source = provision.source(finder)
    assert "Resmî Gazete, ilk yayım, sayı 33444" in source.evidence.citation
    assert source.evidence.url == published.url
    assert source.source_status == "Official Gazette first publication (issue 33444)"
