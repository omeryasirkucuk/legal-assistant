"""Resolve known instruments from a local index of official titles."""

import asyncpg

from legal_api.retrieval.references import name_match
from legal_api.sources.gazette import PREFIX
from legal_api.sources.types import StatuteRef

# Resolve exact and unambiguous near titles. A live response is still verified by recovery.
NEAR_TITLE = 0.77
NEAR_MARGIN = 0.13


async def find_instrument(conn: asyncpg.Connection, title: str, number: str = "") -> StatuteRef | None:
    key = await conn.fetchval("SELECT instrument_title_key($1)", title) if title else ""
    if key and len(key) <= 500:
        rows = await conn.fetch("""
            SELECT *, instrument_title_key(title) AS title_key,
                   similarity(instrument_title_key(title), $1) AS score
            FROM instrument_registry
            WHERE (instrument_title_key(title) = $1 OR instrument_title_key(title) % $1)
              AND ($2 = '' OR number = $2)
              AND kind <> 'MULGA'
            ORDER BY (instrument_title_key(title) = $1) DESC, score DESC, statute_id
            LIMIT 8
        """, key, number)
        exact = [r for r in rows if r["title_key"] == key or name_match(title, r["title"]) == "exact"]
        canonical = [row for row in exact if not row["statute_id"].startswith(PREFIX)]
        if exact:
            rows = canonical or exact
            if len(rows) != 1:
                return None
        else:
            rows = [row for row in rows if not row["statute_id"].startswith(PREFIX)]
            if (not rows or rows[0]["score"] < NEAR_TITLE
                    or (len(rows) > 1 and rows[0]["score"] - rows[1]["score"] < NEAR_MARGIN)):
                return None
    elif number and not title:
        rows = await conn.fetch("""
            SELECT * FROM instrument_registry WHERE number = $1 AND kind = 'KANUN'
            ORDER BY statute_id LIMIT 2
        """, number)
        canonical = [row for row in rows if not row["statute_id"].startswith(PREFIX)]
        rows = canonical or rows
        if len(rows) != 1:
            return None
    else:
        return None
    row = rows[0]
    return StatuteRef(row["statute_id"], row["number"], row["title"], row["kind"],
                      row["gazette_no"], row["url"])
