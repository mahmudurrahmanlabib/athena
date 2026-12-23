"""The console search's index (search.py): one row per searchable thing, kept in step by the database itself."""

from __future__ import annotations

from sqlalchemy import Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base


class SearchDoc(Base):
    """What can be searched, as text. Triggers on the source tables write it (migrations/1601_search_index.py), so no
    code path can forget to, and a row deleted there (retention, forgetting a customer) leaves here at the same moment."""

    __tablename__ = "search_docs"
    # A UNIQUE pair, not the source's id as the key: ids are only unique within a kind.
    __table_args__ = (UniqueConstraint("kind", "ref"), {"sqlite_autoincrement": True})
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)  # the full-text index's rowid
    kind: Mapped[str] = mapped_column(String(16))  # case | customer | note | draft | incident | resource | issue | knowledge
    ref: Mapped[str] = mapped_column(String(64))  # the source row's id
    parent: Mapped[str | None] = mapped_column(String(64), index=True)  # the case (note, issue) or incident (resource) it's on
    title: Mapped[str] = mapped_column(Text, default="")
    body: Mapped[str] = mapped_column(Text, default="")
