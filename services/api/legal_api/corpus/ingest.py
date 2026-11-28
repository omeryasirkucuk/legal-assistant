"""Load decisions from the public dataset's parquet files into the local corpus.

    uv run python -m legal_api.corpus.ingest FILE.parquet [FILE2.parquet ...|DIR]
        [--chamber NAME=LIMIT ...] [--limit N] [--topic KEYWORD ...]

Each argument may be a parquet file or a directory of parquet files; chamber caps and the
row limit apply across all of them together. `--topic` keeps only decisions whose text
mentions at least one of the given practice keywords (Turkish case-folding applies), so
the archive grows with decisions on everyday disputes instead of a blind sample.
Without --chamber every row is loaded (up to --limit). Re-running skips decisions that
are already present, so an interrupted run resumes where it stopped. Embeddings are
computed separately (legal_api.corpus.embed).
"""

from __future__ import annotations

import argparse
import asyncio
from collections import Counter
from pathlib import Path

import asyncpg
import pyarrow.parquet as pq

from legal_api.config import get_settings
from legal_api.corpus.chunking import chunk_text
from legal_api.corpus.records import DecisionRecord, from_dataset_row
from legal_api.grounding.normalize import tr_fold

COLUMNS = ["id", "source", "document_id", "court", "esas_no", "karar_no", "karar_tarihi",
           "text", "raw_sha256"]

BATCH = 500

# Cheap Turkish case-fold for the topic scan: full tr_fold() normalises the whole text
# (NFC, whitespace collapse), which costs milliseconds per decision on an ARM server.
_TOPIC_FOLD = str.maketrans({"I": "ı", "İ": "i", "Ç": "ç", "Ğ": "ğ", "Ö": "ö",
                             "Ş": "ş", "Ü": "ü"})


def topic_match(text: str, topics: set[str]) -> bool:
    return any(word in text.translate(_TOPIC_FOLD).lower() for word in topics)


def asyncpg_dsn() -> str:
    return get_settings().database_url.replace("postgresql+asyncpg://", "postgresql://", 1)


def parquet_files(paths: list[Path]) -> list[Path]:
    files: list[Path] = []
    for path in paths:
        if not path.exists():
            raise SystemExit(f"no parquet files at {path}")
        found = sorted(path.glob("*.parquet")) if path.is_dir() else [path]
        if not found:
            raise SystemExit(f"no parquet files at {path}")
        files.extend(found)
    return files


def parse_topics(raw: list[str]) -> set[str]:
    """Fold comma-separated keyword lists into one case-insensitive set."""
    keywords = {word.strip() for item in raw for word in item.split(",")}
    return {tr_fold(word) for word in keywords if word}


def select_rows(files: list[Path], chamber_limits: dict[str, int] | None, limit: int | None,
                topics: set[str] | None = None):
    taken: Counter[str] = Counter()
    total = 0
    for file in files:
        for batch in pq.ParquetFile(file).iter_batches(batch_size=2048, columns=COLUMNS):
            for row in batch.to_pylist():
                if limit is not None and total >= limit:
                    return
                if not row.get("text"):
                    continue
                if topics and not topic_match(row["text"], topics):
                    continue
                court = (row.get("court") or "").strip()
                if chamber_limits is not None:
                    cap = chamber_limits.get(court)
                    if cap is None or taken[court] >= cap:
                        continue
                taken[court] += 1
                total += 1
                yield row


async def insert(conn: asyncpg.Connection, records: list[DecisionRecord]) -> int:
    existing = {r["id"] for r in await conn.fetch(
        "SELECT id FROM corpus_decisions WHERE id = ANY($1::text[])", [r.id for r in records])}
    fresh = [r for r in records if r.id not in existing]
    if not fresh:
        return 0
    async with conn.transaction():
        await conn.copy_records_to_table(
            "corpus_decisions",
            columns=["id", "source", "chamber", "case_no", "decision_no", "decision_date", "url",
                     "text", "raw_sha256"],
            records=[(r.id, r.source, r.chamber, r.case_no, r.decision_no, r.decision_date, r.url,
                      r.text, r.raw_sha256) for r in fresh],
        )
        await conn.copy_records_to_table(
            "corpus_chunks",
            columns=["decision_id", "ordinal", "start_char", "text"],
            records=[(r.id, c.ordinal, c.start, c.text) for r in fresh for c in chunk_text(r.text)],
        )
    return len(fresh)


async def cache_decisions(conn: asyncpg.Connection, records: list[DecisionRecord]) -> None:
    """Index public live decisions once, including concurrent fetches of the same text."""
    async with conn.transaction():
        for record in records:
            inserted = await conn.fetchval(
                """INSERT INTO corpus_decisions
                       (id, source, chamber, case_no, decision_no, decision_date, url, text, raw_sha256)
                   VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
                   ON CONFLICT (id) DO NOTHING RETURNING id""",
                record.id, record.source, record.chamber, record.case_no, record.decision_no,
                record.decision_date, record.url, record.text, record.raw_sha256)
            if inserted:
                await conn.copy_records_to_table(
                    "corpus_chunks", columns=["decision_id", "ordinal", "start_char", "text"],
                    records=[(record.id, c.ordinal, c.start, c.text) for c in chunk_text(record.text)],
                )


async def run(files: list[Path], chamber_limits: dict[str, int] | None, limit: int | None,
              topics: set[str] | None = None) -> None:
    conn = await asyncpg.connect(asyncpg_dsn())
    try:
        batch: list[DecisionRecord] = []
        loaded = 0
        scanned = 0
        for row in select_rows(files, chamber_limits, limit, topics):
            batch.append(from_dataset_row(row))
            if len(batch) == BATCH:
                loaded += await insert(conn, batch)
                scanned += len(batch)
                print(f"{scanned} selected, {loaded} new decisions", flush=True)
                batch.clear()
        if batch:
            loaded += await insert(conn, batch)
            scanned += len(batch)
        names = ", ".join(f.name for f in files)
        print(f"{names}: selected {scanned}, loaded {loaded} new decisions", flush=True)
    finally:
        await conn.close()


def chamber_limits(specs: list[str]) -> dict[str, int] | None:
    """Parse `NAME=LIMIT` chamber caps, several per flag when comma-separated."""
    pairs = [part for spec in specs for part in spec.split(",") if part.strip()]
    return {name.strip(): int(cap) for name, cap in
            (pair.rsplit("=", 1) for pair in pairs)} or None


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("files", type=Path, nargs="+")
    parser.add_argument("--chamber", action="append", default=[], metavar="NAME=LIMIT")
    parser.add_argument("--limit", type=int)
    parser.add_argument("--topic", action="append", default=[], metavar="KEYWORD")
    args = parser.parse_args()
    topics = parse_topics(args.topic) or None
    asyncio.run(run(parquet_files(args.files), chamber_limits(args.chamber), args.limit, topics))


if __name__ == "__main__":
    main()
