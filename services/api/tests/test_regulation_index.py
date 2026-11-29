"""Regulations in the local statute index: registry keys that cannot be mistaken for law
numbers, citations by official title, regulation-format article splitting, and a corpus sync
that skips a regulation it cannot trust without stopping the rest."""

from datetime import UTC, datetime
from pathlib import Path

import asyncpg
import pytest

from legal_api.agent.sources import SourceFinder
from legal_api.corpus import statutes as corpus_statutes
from legal_api.corpus.ingest import asyncpg_dsn
from legal_api.corpus.statutes import (CORE_LAWS, CORE_REGULATIONS, regulation_key,
                                       split_articles)
from legal_api.grounding.evidence import EvidenceLedger, article_citation
from legal_api.retrieval.statutes import StatuteHit, get_article, indexed_laws, law_number_of
from legal_api.sources.types import Article, StatuteRef

FIXTURES = Path(__file__).parent / "fixtures" / "tr"
# A registry key no real instrument carries, so the seeded row's cleanup cannot touch a
# regulation a populated index already holds.
REGULATION_KEY = "R999999"
REGULATION_TITLE = "KARAYOLLARI TRAFİK YÖNETMELİĞİ"
REGULATION_URL = "https://www.mevzuat.gov.tr/mevzuat?MevzuatNo=8182&MevzuatTur=7&MevzuatTertip=5"


def test_regulation_keys_never_collide_with_law_numbers():
    keys = [regulation_key(no) for no, _ in CORE_REGULATIONS]
    assert len(set(keys)) == len(keys)
    assert not any(key.isdigit() for key in keys)     # a registry key is never a law number
    assert not set(keys) & set(CORE_LAWS)
    assert len(CORE_REGULATIONS) >= 30


def test_law_number_of_resolves_regulations_by_key_and_name():
    laws = {"2004": "İCRA VE İFLAS KANUNU", REGULATION_KEY: REGULATION_TITLE,
            "R23818": "BİLİRKİŞİLİK YÖNETMELİĞİ"}
    # The planner may copy the listed key verbatim, or name the regulation.
    assert law_number_of(REGULATION_KEY, laws) == REGULATION_KEY
    assert law_number_of("Karayolları Trafik Yönetmeliği", laws) == REGULATION_KEY
    assert law_number_of("bilirkişilik yönetmeliği", laws) == "R23818"
    assert law_number_of("2004", laws) == "2004"
    # A bare registry number is not a law number: it resolves to nothing, not to some law.
    assert law_number_of("8182", laws) is None


def test_article_citation_names_the_regulation_and_links_mevzuat_gov_tr():
    statute = StatuteRef("8182", "8182", REGULATION_TITLE, "YONETMELIK", None, REGULATION_URL)
    article = Article(statute, "id", "5", "Araç sahibi değişikliğini ... bildirir.", None,
                      REGULATION_URL)
    assert article_citation(article) == "Karayolları Trafik Yönetmeliği, m. 5"


def test_local_regulation_hit_is_cited_by_official_title():
    finder = SourceFinder(EvidenceLedger(), None, None)
    hit = StatuteHit(1, REGULATION_KEY, REGULATION_TITLE, "8182", "5", "Tescil",
                     "Araç sahibi değişikliğini on beş gün içinde bildirir.", REGULATION_URL,
                     datetime.now(UTC))
    evidence = finder.article_source(hit).evidence
    assert evidence.citation == "Karayolları Trafik Yönetmeliği, m. 5"
    assert "mevzuat.gov.tr" in evidence.url and "MevzuatNo=8182" in evidence.url


def test_split_articles_on_a_regulation_format_document():
    articles = split_articles((FIXTURES / "regulation_sample.txt").read_text(encoding="utf-8"))
    assert [a.label for a in articles] == ["1", "2", "3", "4", "ek 1", "5", "6"]
    assert articles[0].text.startswith("Madde 1")
    assert "İlk oturum" in articles[3].heading
    assert articles[3].text.startswith("Madde 4") and "ilk oturuma bizzat" in articles[3].text
    assert articles[3].section == "Sürecin Yürütülmesi"   # a new chapter resets the path
    assert "yürürlüğe girer" in articles[5].text
    # The split itself is what the regulation sync validates before indexing.
    corpus_statutes._regulation_split_ok("sample", articles)


def test_regulation_split_guard_rejects_anomalies():
    articles = split_articles((FIXTURES / "regulation_sample.txt").read_text(encoding="utf-8"))
    with pytest.raises(ValueError):
        corpus_statutes._regulation_split_ok("sample", articles[:1])   # a single "article"
    # Articles that carry no entry-into-force wording anywhere: probably not articles at all.
    junk = [corpus_statutes.ParsedArticle("main", "1", "", "Madde 1 – Deneme metni."),
            corpus_statutes.ParsedArticle("main", "2", "", "Madde 2 – Başka bir metin.")]
    with pytest.raises(ValueError):
        corpus_statutes._regulation_split_ok("sample", junk)


def test_split_articles_accepts_the_figure_dash_some_regulations_use():
    # The court-registry regulation's consolidated text separates label and text with a
    # figure dash (U+2012) instead of the hyphen the laws use.
    text = ("Amaç\nMADDE 1 \u2012 (1) Bu Yönetmelik usul ve esasları düzenler.\n\n"
            "Yürürlük\nMADDE 2 \u2012 (1) Bu Yönetmelik yayımı tarihinde yürürlüğe girer.")
    assert [a.label for a in split_articles(text)] == ["1", "2"]


async def test_sync_skips_an_unsplittable_regulation_and_continues(monkeypatch, capsys):
    regulations = [("1", "A YÖNETMELİĞİ"), ("2", "B YÖNETMELİĞİ"), ("3", "C YÖNETMELİĞİ")]
    indexed = []

    async def fake_index(_conn, _statutes, registry_no, expected_title):
        indexed.append(registry_no)
        if registry_no == "2":
            raise ValueError("split into 1 articles")
        return StatuteRef(registry_no, registry_no, expected_title, "KKY", None, REGULATION_URL)

    monkeypatch.setattr(corpus_statutes, "index_regulation", fake_index)
    failed = await corpus_statutes.sync_instruments(None, None, [], regulations)
    assert indexed == ["1", "2", "3"]              # one bad document stops nothing
    assert failed == ["2"]
    assert "FAILED" in capsys.readouterr().out


async def test_get_article_finds_a_regulation_article():
    """Exact article lookup by regulation name and by registry key, from a seeded index."""
    pool = await asyncpg.create_pool(asyncpg_dsn(), min_size=1)
    try:
        async with pool.acquire() as conn:
            await conn.execute("DELETE FROM statute_articles WHERE law_number = $1",
                               REGULATION_KEY)
            now = datetime.now(UTC)
            await conn.execute(
                "INSERT INTO statute_articles (law_number, law_title, statute_id, kind, "
                "label, position, heading, section, text, url, fetched_at) "
                "VALUES ($1, $2, '8182', 'main', '5', 0, 'Tescil', '', $3, $4, $5)",
                REGULATION_KEY, REGULATION_TITLE, "Araç sahibi değişikliğini bildirir.",
                REGULATION_URL, now)
            laws = await indexed_laws(conn)
            assert laws[REGULATION_KEY] == REGULATION_TITLE
            by_name = await get_article(conn, "Karayolları Trafik Yönetmeliği", "5")
            by_key = await get_article(conn, REGULATION_KEY, "5")
            assert by_name is not None and by_key is not None
            assert by_name.law_number == by_key.law_number == REGULATION_KEY
            assert by_name.label == "5"
            # A law with the registry number's digits does not exist; lookup stays empty.
            assert await get_article(conn, "8182", "5") is None
    finally:
        async with pool.acquire() as conn:
            await conn.execute("DELETE FROM statute_articles WHERE law_number = $1",
                               REGULATION_KEY)
        await pool.close()
