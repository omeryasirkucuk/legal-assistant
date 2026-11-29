"""Resolve known instruments from a local index of official titles."""

import asyncpg

from legal_api.sources.gazette import PREFIX
from legal_api.sources.types import StatuteRef

# Resolve exact and unambiguous near titles. The live response is still verified.
NEAR_TITLE = 0.77
NEAR_MARGIN = 0.13


async def find_instrument(conn: asyncpg.Connection, title: str, number: str = "") -> StatuteRef | None:
    key = await conn.fetchval("SELECT instrument_title_key($1)", title) if title else ""
    if key and len(key) <= 500:
        rows = await conn.fetch("""
            SELECT * FROM instrument_registry
            WHERE instrument_title_key(title) = $1 AND ($2 = '' OR number = $2)
              AND kind <> 'MULGA'
            ORDER BY statute_id LIMIT 8
        """, key, number)
        if not rows:
            # The default trigram threshold creates a broad bitmap, or prompts a table scan.
            # Set the retrieval threshold only for this lookup and keep the stricter winner rule.
            async with conn.transaction():
                await conn.execute(
                    "SELECT set_config('pg_trgm.similarity_threshold', $1, true)",
                    f"{NEAR_TITLE - NEAR_MARGIN:.2f}",
                )
                rows = await conn.fetch("""
                    SELECT *, similarity(instrument_title_key(title), $1) AS score
                    FROM instrument_registry
                    WHERE instrument_title_key(title) % $1 AND ($2 = '' OR number = $2)
                      AND kind <> 'MULGA' AND statute_id NOT LIKE 'gazette:%'
                    ORDER BY score DESC, statute_id LIMIT 2
                """, key, number)
            if (not rows or rows[0]["score"] < NEAR_TITLE
                    or (len(rows) > 1 and rows[0]["score"] - rows[1]["score"] < NEAR_MARGIN)):
                return None
            rows = rows[:1]
    elif number and not title:
        rows = await conn.fetch("""
            SELECT * FROM instrument_registry WHERE number = $1 AND kind = 'KANUN'
            ORDER BY statute_id LIMIT 8
        """, number)
    else:
        return None
    canonical = [row for row in rows if not row["statute_id"].startswith(PREFIX)]
    unique = canonical or rows
    if len(unique) != 1:
        return None
    row = unique[0]
    return StatuteRef(row["statute_id"], row["number"], row["title"], row["kind"],
                      row["gazette_no"], row["url"])
