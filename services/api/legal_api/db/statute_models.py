"""Local copy of core legislation, one row per article, for search and fast lookup."""

from __future__ import annotations

from datetime import date, datetime

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    Boolean,
    Computed,
    Date,
    DateTime,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    false,
    func,
)
from sqlalchemy import text as sql_text
from sqlalchemy.dialects.postgresql import TSVECTOR
from sqlalchemy.orm import Mapped, mapped_column

from legal_api.db.base import Base
from legal_api.db.corpus_models import EMBEDDING_DIM


class StatuteArticle(Base):
    __tablename__ = "statute_articles"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    law_number: Mapped[str] = mapped_column(String(16), index=True)   # "2004"
    law_title: Mapped[str] = mapped_column(Text)
    statute_id: Mapped[str] = mapped_column(String(32))               # Bedesten legislation id
    kind: Mapped[str] = mapped_column(String(16))                     # main | additional | temporary
    label: Mapped[str] = mapped_column(String(32))                    # "269/a", "ek 1"
    position: Mapped[int] = mapped_column(Integer)                    # order within the law
    heading: Mapped[str] = mapped_column(Text, default="")            # marginal title
    # Titles of the parts and chapters the article sits in, outermost first, joined by " > "
    # ("Lease contract > Crop lease"): the same marginal title means different things in
    # different chapters, so the chapter decides which regime an article belongs to.
    section: Mapped[str] = mapped_column(Text, default="", server_default="")
    text: Mapped[str] = mapped_column(Text)
    url: Mapped[str] = mapped_column(Text)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    tsv: Mapped[str] = mapped_column(
        TSVECTOR, Computed("to_tsvector('turkish', heading || ' ' || text)", persisted=True))
    embedding: Mapped[list[float] | None] = mapped_column(Vector(EMBEDDING_DIM))

    __table_args__ = (
        UniqueConstraint("law_number", "kind", "label"),
        Index("ix_statute_articles_tsv", "tsv", postgresql_using="gin"),
    )


class InstrumentRegistry(Base):
    __tablename__ = "instrument_registry"

    statute_id: Mapped[str] = mapped_column(Text, primary_key=True)
    number: Mapped[str] = mapped_column(Text)
    title: Mapped[str] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(Text)
    gazette_date: Mapped[date | None] = mapped_column(Date)
    gazette_no: Mapped[str | None] = mapped_column(Text)
    url: Mapped[str] = mapped_column(Text)
    registered_at: Mapped[datetime | None] = mapped_column(DateTime)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        Index("ix_instrument_registry_title", sql_text("instrument_title_key(title) gin_trgm_ops"),
              postgresql_using="gin", postgresql_with={"fastupdate": "off"}),
    )


class InstrumentRegistrySync(Base):
    __tablename__ = "instrument_registry_sync"

    kind: Mapped[str] = mapped_column(Text, primary_key=True)
    next_page: Mapped[int] = mapped_column(Integer, server_default="1")
    complete: Mapped[bool] = mapped_column(Boolean, server_default=false())
    synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    published_through: Mapped[date | None] = mapped_column(Date)
