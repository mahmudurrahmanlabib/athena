"""The model-call ledger: one row per call to a model, with its tokens, cost and purpose (ledger.py, sprint task D)."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import DateTime, Float, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base, new_id, now


class ModelCall(Base):
    __tablename__ = "model_calls"  # created by migrations/1404_model_calls.py
    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("mcl"))
    case_id: Mapped[str | None] = mapped_column(String(40), index=True)
    run_id: Mapped[str | None] = mapped_column(String(40), index=True)  # agent_runs.id, when the call was part of a run
    provider: Mapped[str] = mapped_column(String(40), default="")  # anthropic | openrouter | openai | typesafe | claude-code ...
    model: Mapped[str] = mapped_column(String(160), default="")
    purpose: Mapped[str] = mapped_column(String(32), default="", index=True)  # jev | draft | triage | check | ask | holding ...
    question_id: Mapped[str | None] = mapped_column(String(200))  # Jev: "<caller's purpose>:<question ids>"
    input_tokens: Mapped[int] = mapped_column(Integer, default=0)  # every input token, cache reads included
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cache_read_tokens: Mapped[int] = mapped_column(Integer, default=0)  # the part of input_tokens read from a prompt cache
    cost_usd: Mapped[float | None] = mapped_column(Float)  # None: no price is known for the model
    latency_ms: Mapped[int | None] = mapped_column(Integer)
    # Who asked, for a chat or an ask (people's ids, or "slack:U123" for someone Athena doesn't know); None for Athena's own
    # work. Added by migrations/1415_model_call_asker.py.
    asker: Mapped[str | None] = mapped_column(String(100), index=True)
    outcome: Mapped[str] = mapped_column(String(16), default="ok")  # ok | error | cancelled
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now, index=True)
