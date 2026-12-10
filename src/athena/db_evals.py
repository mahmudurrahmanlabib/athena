"""Eval cases: each rejected draft and each substantive edit, kept to replay a change against (evals.py, task N)."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import JSON, DateTime, Float, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base, new_id, now


class EvalCase(Base):
    __tablename__ = "eval_cases"  # created by migrations/1414_eval_cases.py
    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("evc"))
    org_id: Mapped[str] = mapped_column(String(64), index=True)
    kind: Mapped[str] = mapped_column(String(16))  # reject | edit
    case_id: Mapped[str | None] = mapped_column(String(40), index=True)
    product_id: Mapped[str | None] = mapped_column(String(40), index=True)
    draft_id: Mapped[str] = mapped_column(String(40), unique=True)  # the bad draft (Athena's own revision)
    created_by: Mapped[str] = mapped_column(String(100), default="")  # the reviewer who rejected or edited it
    # What replay needs, scrubbed of personal data: {subject, message, thread: [{from, text}], product}
    state: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    bad_draft: Mapped[str] = mapped_column(Text, default="")
    expected: Mapped[str] = mapped_column(Text, default="")  # the edited text a person sent; "" for a reject
    note: Mapped[str] = mapped_column(Text, default="")  # the reject reason
    tags: Mapped[list[Any]] = mapped_column(JSON, default=list)
    similarity: Mapped[float] = mapped_column(Float, default=0.0)  # bad draft vs expected (edits)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now, index=True)
