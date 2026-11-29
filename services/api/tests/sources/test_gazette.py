from datetime import date

import httpx
import pytest

from legal_api.sources.gateway import Gateway, SourceError
from legal_api.sources.gazette import BASE, first_publication, gazette_titles

ISSUE = """
<p>28 Kasım 2026 Tarihli ve 33444 Sayılı Resmî Gazete</p>
<p>KANUN</p>
<p><a href="20261128-1.htm">7598&nbsp; Türk Kızılay Kanunu</a></p>
<p><a href="https://example.net/eskiler/2026/11/20261128-2.htm">8000 Dış belge</a></p>
<p>YARGI BÖLÜMÜ</p>
<p><a href="20261128-22.htm">Yargıtay kararı</a></p>
<p><a href="20261128M1.htm">Mükerrer</a></p>
"""
SUPPLEMENT = """
<p>28 Kasım 2026 Tarihli ve 33444 Sayılı Resmî Gazete</p>
<p>YÖNETMELİK</p>
<p><a href="20261128M1-1.htm">–– Örnek Kurum Yönetmeliği</a></p>
"""
LAW = """
<p>TÜRK KIZILAY KANUNU</p><p>Kanun No. 7598</p>
<p>Amaç</p><p>MADDE 1 - (1) Birinci madde.</p>
"""


async def test_publication_lookup_reads_only_validated_official_issue_links():
    requests = []

    def respond(request):
        filename = request.url.path.rsplit("/", 1)[-1]
        requests.append(filename)
        raw = {"20261128.htm": ISSUE, "20261128M1.htm": SUPPLEMENT,
               "20261128-1.htm": LAW, "20261128M1-1.htm": "Yanlış belge"}[filename]
        return httpx.Response(200, content=raw.encode("cp1254"),
                              headers={"Content-Type": "text/html"})

    gateway = Gateway(transport=httpx.MockTransport(respond), min_interval=0, shared=False)
    try:
        law, regulation = await gazette_titles(gateway, date(2026, 11, 28))
        assert law.ref.number == "7598"
        assert law.ref.gazette_no == "33444"
        assert regulation.ref.title == "Örnek Kurum Yönetmeliği"
        assert law.ref.url == f"{BASE}/eskiler/2026/11/20261128-1.htm"
        assert "MADDE 1" in await first_publication(gateway, law.ref)
        with pytest.raises(SourceError, match="publication title"):
            await first_publication(gateway, regulation.ref)
        assert requests == ["20261128.htm", "20261128M1.htm",
                            "20261128-1.htm", "20261128M1-1.htm"]
    finally:
        await gateway.aclose()
