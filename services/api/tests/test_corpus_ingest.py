"""Selection and resume behaviour of the offline decision ingest (no database, no network)."""

from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

from legal_api.corpus.ingest import BATCH, chamber_limits, parquet_files, parse_topics, select_rows
from legal_api.corpus.records import DecisionRecord


def row(identifier: str, court: str = "3. Hukuk Dairesi", text: str = "kira bedeli ödenmedi",
         date: str = "2025-04-01") -> dict:
    return {"id": f"yargitay:{identifier}", "source": "yargitay", "document_id": identifier,
            "court": court, "esas_no": "2025/1", "karar_no": "2025/2", "karar_tarihi": date,
            "text": text, "raw_sha256": "sha256:" + "0" * 64}


def write_parquet(path: Path, rows: list[dict]) -> Path:
    columns = ["id", "source", "document_id", "court", "esas_no", "karar_no", "karar_tarihi",
               "text", "raw_sha256"]
    table = pa.table({column: [r[column] for r in rows] for column in columns})
    pq.write_table(table, path)
    return path


def test_chamber_caps_apply_across_all_files_together(tmp_path):
    first = write_parquet(tmp_path / "a.parquet", [row("1"), row("2"), row("3", court="4. Hukuk Dairesi")])
    second = write_parquet(tmp_path / "b.parquet", [row("4"), row("5", court="4. Hukuk Dairesi")])
    caps = {"3. Hukuk Dairesi": 3, "4. Hukuk Dairesi": 1}

    picked = [r["id"] for r in select_rows([first, second], caps, None)]

    assert picked == ["yargitay:1", "yargitay:2", "yargitay:3", "yargitay:4"]
    assert sum(1 for i in picked if i.endswith(("1", "2", "4"))) == 3


def test_limit_is_global_and_rows_without_text_are_skipped(tmp_path):
    file = write_parquet(tmp_path / "a.parquet", [row("1"), {**row("2"), "text": ""},
                                                 row("3"), row("4")])
    picked = [r["id"] for r in select_rows([file], {"3. Hukuk Dairesi": 10}, 2)]

    assert picked == ["yargitay:1", "yargitay:3"]


def test_topic_filter_matches_folded_turkish_keywords(tmp_path):
    file = write_parquet(tmp_path / "a.parquet", [
        row("1", text="Davalı KİRA BEDELİNİ ödemedi."),
        row("2", text="Tüketici işlemine ayıp isnadı yapıldı."),
        row("3", text="Dosya işin esası incelenmeksizin iade edildi."),
    ])
    picked = [r["id"] for r in select_rows([file], None, None, parse_topics(["kira bedeli", "ayıp"]))]
    assert picked == ["yargitay:1", "yargitay:2"]


def test_parse_topics_folds_case_and_splits_lists():
    assert parse_topics(["KİRA, Tahliye", "işe iade"]) == {"kira", "tahliye", "işe iade"}


def test_chamber_caps_parse_several_pairs_per_flag():
    assert chamber_limits(["3. Hukuk Dairesi=1500, 4. Hukuk Dairesi=200",
                           "Hukuk Genel Kurulu=1274"]) == {
        "3. Hukuk Dairesi": 1500, "4. Hukuk Dairesi": 200, "Hukuk Genel Kurulu": 1274}
    assert chamber_limits([]) is None


def test_parquet_files_expands_directories_and_reports_missing_input(tmp_path):
    write_parquet(tmp_path / "a.parquet", [row("1")])
    (tmp_path / "notes.txt").write_text("not parquet")

    assert [p.name for p in parquet_files([tmp_path])] == ["a.parquet"]

    try:
        parquet_files([tmp_path / "missing"])
    except SystemExit:
        pass
    else:
        raise AssertionError("missing input must stop the run")


def record(identifier: str) -> DecisionRecord:
    return DecisionRecord(id=f"yargitay:{identifier}", source="yargitay",
                          chamber="3. Hukuk Dairesi", case_no="2025/1", decision_no="2025/2",
                          decision_date=None, url="https://example.test/1", text="kira bedeli",
                          raw_sha256="0" * 64)


class FakeConnection:
    """Records writes so an ingest re-run can be checked without a database."""

    def __init__(self):
        self.existing: set[str] = set()
        self.decisions: list[tuple] = []
        self.chunks: list[tuple] = []

    async def fetch(self, sql, ids):
        return [{"id": identifier} for identifier in ids if identifier in self.existing]

    def transaction(self):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    async def copy_records_to_table(self, table, columns, records):
        (self.decisions if table == "corpus_decisions" else self.chunks).extend(records)
        for record in records:
            if table == "corpus_decisions":
                self.existing.add(record[0])


async def test_reloading_skips_decisions_already_in_the_archive():
    from legal_api.corpus.ingest import insert

    conn = FakeConnection()
    batch = [record(str(i)) for i in range(BATCH + 1)]

    first = await insert(conn, batch)
    second = await insert(conn, batch)

    assert (first, second) == (BATCH + 1, 0)
    assert len(conn.decisions) == BATCH + 1
    # Each short decision is one chunk, written exactly once; the re-run adds nothing.
    assert len(conn.chunks) == BATCH + 1
