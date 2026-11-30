from datetime import UTC, datetime

from legal_api.retrieval import statutes


async def test_batched_statute_search_keeps_hybrid_ranking_per_query(monkeypatch):
    queries = ["komisyon", "ilan faaliyeti"]
    vectors = [[0.1], [0.2]]
    rows = {
        i: {"id": i, "law_number": "6098", "law_title": "Türk Borçlar Kanunu",
            "statute_id": "law", "label": str(i), "heading": "", "text": "Article text",
            "url": "", "fetched_at": datetime.now(UTC), "section": ""}
        for i in range(1, 4)
    }
    batches = []

    def embed_queries(texts):
        batches.append(texts)
        return vectors

    class Connection:
        async def fetch(self, sql, *args):
            if sql == statutes._FTS_SQL:
                return [{"id": i} for i in ([1, 3] if args[0] == queries[0] else [2, 1])]
            if sql == statutes._VECTOR_SQL:
                return [{"id": i} for i in ([3, 2] if args[0] == vectors[0] else [2, 3])]
            assert sql == statutes._ROWS_SQL
            return [rows[i] for i in args[0]]

    monkeypatch.setattr(statutes, "embed_queries", embed_queries)
    results = await statutes.search_statute_queries(Connection(), queries, limit=1)
    assert batches == [queries]
    assert [[hit.id for hit in hits] for hits in results] == [[3], [2]]
