"""Customer replies Athena sends for a person after a short delay (autosend.py, `features: {auto_send: true}`).

Created by migrations/0580_auto_send.py. One row per draft revision Athena planned to send: who it goes out under,
which mode allowed it, when it is due, and how it ended.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import DateTime, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base, new_id, now

# scheduled: waiting out the delay; sending: the supervisor took it; then one of
# sent (approved as the person and delivered), cancelled (a person stopped it), skipped (no longer eligible when due;
# the draft waits for a person as usual) or failed (the approval or the delivery failed).
STATUSES = ("scheduled", "sending", "sent", "cancelled", "skipped", "failed")


class AutoSend(Base):
    __tablename__ = "auto_sends"
    __table_args__ = (UniqueConstraint("draft_id", "revision", name="uq_auto_send_revision"),)
    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("asn"))
    org_id: Mapped[str] = mapped_column(String(64), index=True)
    draft_id: Mapped[str] = mapped_column(String(40), index=True)
    revision: Mapped[int] = mapped_column(Integer)
    content_hash: Mapped[str] = mapped_column(String(64))  # the exact bytes the person's approval will name
    case_id: Mapped[str] = mapped_column(String(40), index=True)
    product_id: Mapped[str | None] = mapped_column(String(40))
    user_id: Mapped[str] = mapped_column(String(100), index=True)  # whose name it goes out under (users.id)
    mode: Mapped[str] = mapped_column(String(16))  # routine | all: what allowed it
    status: Mapped[str] = mapped_column(String(16), default="scheduled", index=True)
    due_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    reason: Mapped[str] = mapped_column(Text, default="")  # why it was cancelled, skipped or failed
    decided_by: Mapped[str | None] = mapped_column(String(100))  # who cancelled it
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now, index=True)
    done_at: Mapped[datetime | None] = mapped_column(DateTime)
