"""Persistent state. The database, not the model or a workflow run, is the source of truth."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    create_engine,
    event,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker


def now() -> datetime:
    """Naive UTC, so SQLite and PostgreSQL compare timestamps the same way."""
    return datetime.now(UTC).replace(tzinfo=None)


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


class Base(DeclarativeBase):
    type_annotation_map = {dict[str, Any]: JSON, list[Any]: JSON}


class Customer(Base):
    __tablename__ = "customers"
    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("cus"))
    org_id: Mapped[str] = mapped_column(String(64), index=True)
    name: Mapped[str] = mapped_column(String(200), default="")
    email: Mapped[str | None] = mapped_column(String(320), index=True)
    external_ids: Mapped[dict[str, Any]] = mapped_column(default=dict)
    meta: Mapped[dict[str, Any]] = mapped_column(default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)


class Case(Base):
    __tablename__ = "cases"
    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("case"))
    org_id: Mapped[str] = mapped_column(String(64), index=True)
    kind: Mapped[str] = mapped_column(String(32), default="customer")  # customer | community | web_change | release | internal
    title: Mapped[str] = mapped_column(String(500), default="")
    status: Mapped[str] = mapped_column(String(32), default="new", index=True)
    severity: Mapped[str] = mapped_column(String(8), default="sev3")
    product: Mapped[str | None] = mapped_column(String(100))
    # products.id when `product` names a known product. Not a database foreign key, so older databases gain it by ALTER TABLE.
    product_id: Mapped[str | None] = mapped_column(String(40), index=True)
    category: Mapped[str | None] = mapped_column(String(100))
    customer_id: Mapped[str | None] = mapped_column(ForeignKey("customers.id"), index=True)
    assignee: Mapped[str | None] = mapped_column(String(64))
    source: Mapped[str] = mapped_column(String(64), default="manual")
    connector: Mapped[str | None] = mapped_column(String(64))
    thread_ref: Mapped[str | None] = mapped_column(String(300), index=True)
    # The helpdesk mailbox a conversation is in (FreeScout's mailbox id and name), which decides who sees the case
    # (freescout_mailboxes.py). Added to older databases by migrations/1001_case_mailbox.py.
    mailbox_id: Mapped[str | None] = mapped_column(String(40), index=True)
    mailbox: Mapped[str | None] = mapped_column(String(200))
    incident_id: Mapped[str | None] = mapped_column(String(40), index=True)
    summary: Mapped[str] = mapped_column(Text, default="")
    root_cause: Mapped[str] = mapped_column(Text, default="")
    resolution: Mapped[str] = mapped_column(Text, default="")
    needs_attention: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=now, onupdate=now)
    first_response_at: Mapped[datetime | None] = mapped_column(DateTime)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_inbound_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_outbound_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_activity_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    # Round 10 (migrations/1101_helpdesk_state.py): what the helpdesk knows, without its text (helpdesk.py).
    # waiting_since: when the customer started waiting on the team; empty while nobody is waiting.
    waiting_since: Mapped[datetime | None] = mapped_column(DateTime, index=True)
    # last_reply_by: who replied last: an account id, else the teammate's helpdesk name, or "athena".
    last_reply_by: Mapped[str | None] = mapped_column(String(200))
    # external_number: the number the helpdesk shows people (FreeScout's #12345); thread_ref is its id.
    external_number: Mapped[str | None] = mapped_column(String(40))
    # severity_set_by: who rated `severity` (an account id, "athena", "flag", "helpdesk"); empty: unrated (round 10, D9).
    severity_set_by: Mapped[str | None] = mapped_column(String(100))
    meta: Mapped[dict[str, Any]] = mapped_column(default=dict)


class Message(Base):
    __tablename__ = "messages"
    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("msg"))
    case_id: Mapped[str] = mapped_column(ForeignKey("cases.id"), index=True)
    direction: Mapped[str] = mapped_column(String(16))  # inbound | outbound | internal
    author: Mapped[str] = mapped_column(String(200), default="")
    body: Mapped[str] = mapped_column(Text, default="")
    connector: Mapped[str | None] = mapped_column(String(64))
    external_id: Mapped[str | None] = mapped_column(String(300))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)


class Event(Base):
    __tablename__ = "events"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    event_type: Mapped[str] = mapped_column(String(100), index=True)
    org_id: Mapped[str] = mapped_column(String(64))
    source: Mapped[str] = mapped_column(String(64))
    idempotency_key: Mapped[str] = mapped_column(String(300), unique=True)
    correlation_id: Mapped[str | None] = mapped_column(String(300))
    case_id: Mapped[str | None] = mapped_column(String(40))
    payload: Mapped[dict[str, Any]] = mapped_column(default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    # Round 11 (migration 1201): done only once its handler finished; until then intake retries it (events.py).
    processed_at: Mapped[datetime | None] = mapped_column(DateTime, index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(String(500))


class AuditEvent(Base):
    __tablename__ = "audit_events"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    org_id: Mapped[str] = mapped_column(String(64))
    case_id: Mapped[str | None] = mapped_column(String(40), index=True)
    actor: Mapped[str] = mapped_column(String(100))
    action: Mapped[str] = mapped_column(String(100))
    detail: Mapped[dict[str, Any]] = mapped_column(default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)


class Draft(Base):
    """A proposed outbound message or action. Approvals bind to an exact revision + content hash."""

    __tablename__ = "drafts"
    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("drf"))
    case_id: Mapped[str | None] = mapped_column(String(40), index=True)
    incident_id: Mapped[str | None] = mapped_column(String(40))
    thread_key: Mapped[str] = mapped_column(String(120), index=True)  # revisions share a thread_key
    kind: Mapped[str] = mapped_column(String(32))  # reply | followup | ack | community_reply | dev_issue | action | notice
    revision: Mapped[int] = mapped_column(Integer, default=1)
    connector: Mapped[str | None] = mapped_column(String(64))
    destination: Mapped[str | None] = mapped_column(String(300))
    subject: Mapped[str | None] = mapped_column(String(500))
    body: Mapped[str] = mapped_column(Text, default="")
    internal_summary: Mapped[str] = mapped_column(Text, default="")
    evidence: Mapped[list[Any]] = mapped_column(default=list)
    confidence: Mapped[float | None] = mapped_column(Float)
    action: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    required_level: Mapped[int] = mapped_column(Integer, default=3)
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    content_hash: Mapped[str] = mapped_column(String(64))
    created_by: Mapped[str] = mapped_column(String(100), default="athena")
    meta: Mapped[dict[str, Any]] = mapped_column(default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)


class Approval(Base):
    __tablename__ = "approvals"
    __table_args__ = (UniqueConstraint("draft_id", "approver", name="uq_approval_once_per_reviewer"),)
    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("apv"))
    draft_id: Mapped[str] = mapped_column(ForeignKey("drafts.id"), index=True)
    revision: Mapped[int] = mapped_column(Integer)
    content_hash: Mapped[str] = mapped_column(String(64))
    approver: Mapped[str] = mapped_column(String(100))
    decision: Mapped[str] = mapped_column(String(16))  # approve | reject
    note: Mapped[str] = mapped_column(Text, default="")
    via: Mapped[str] = mapped_column(String(32), default="web")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime)


class Outbound(Base):
    __tablename__ = "outbound"
    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("out"))
    draft_id: Mapped[str] = mapped_column(String(40), index=True)
    idempotency_key: Mapped[str] = mapped_column(String(200), unique=True)
    connector: Mapped[str | None] = mapped_column(String(64))
    destination: Mapped[str | None] = mapped_column(String(300))
    status: Mapped[str] = mapped_column(String(16), default="reserved")  # reserved | sending | sent | failed | unknown | refused
    provider_ref: Mapped[str | None] = mapped_column(String(300))
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime)


class ScheduledJob(Base):
    __tablename__ = "scheduled_jobs"
    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("job"))
    case_id: Mapped[str | None] = mapped_column(String(40), index=True)
    kind: Mapped[str] = mapped_column(String(32))
    due_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    dedupe_key: Mapped[str] = mapped_column(String(200), unique=True)
    payload: Mapped[dict[str, Any]] = mapped_column(default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    done_at: Mapped[datetime | None] = mapped_column(DateTime)


class Incident(Base):
    __tablename__ = "incidents"
    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("inc"))
    org_id: Mapped[str] = mapped_column(String(64))
    title: Mapped[str] = mapped_column(String(500))
    status: Mapped[str] = mapped_column(String(16), default="open", index=True)  # open | recovering | resolved
    severity: Mapped[str] = mapped_column(String(8), default="sev2")
    signature: Mapped[str] = mapped_column(String(300), index=True)
    summary: Mapped[str] = mapped_column(Text, default="")
    needs_attention: Mapped[bool] = mapped_column(Boolean, default=True)
    first_seen: Mapped[datetime] = mapped_column(DateTime, default=now)
    last_seen: Mapped[datetime] = mapped_column(DateTime, default=now)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime)


class IncidentResource(Base):
    __tablename__ = "incident_resources"
    __table_args__ = (UniqueConstraint("incident_id", "resource"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    incident_id: Mapped[str] = mapped_column(ForeignKey("incidents.id"), index=True)
    resource: Mapped[str] = mapped_column(String(300))
    status: Mapped[str] = mapped_column(String(16), default="down")
    last_message: Mapped[str] = mapped_column(Text, default="")
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=now)


class DevIssue(Base):
    """Engineering work linked to a case. A merged fix is not a deployed fix is not a verified fix."""

    __tablename__ = "dev_issues"
    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("dev"))
    case_id: Mapped[str] = mapped_column(String(40), index=True)
    url: Mapped[str] = mapped_column(String(500), default="")
    title: Mapped[str] = mapped_column(String(500), default="")
    state: Mapped[str] = mapped_column(String(16), default="open")  # open | fix_proposed | merged | released | deployed | verified | closed
    owner: Mapped[str | None] = mapped_column(String(100))
    next_update_due: Mapped[datetime | None] = mapped_column(DateTime)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=now)


class Knowledge(Base):
    __tablename__ = "knowledge"
    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("kb"))
    org_id: Mapped[str] = mapped_column(String(64), index=True)
    title: Mapped[str] = mapped_column(String(500))
    body: Mapped[str] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(String(32), default="doc")  # doc | procedure | known_issue | release | resolution | policy
    source: Mapped[str] = mapped_column(String(500), default="")
    # Older entries named their product here as text; migrations/1002 moved that to product_id. Nothing reads it any more.
    product: Mapped[str | None] = mapped_column(String(100))
    version: Mapped[str | None] = mapped_column(String(50))
    status: Mapped[str] = mapped_column(String(16), default="proposed", index=True)  # verified | proposed | rejected | deprecated
    customer_id: Mapped[str | None] = mapped_column(String(40), index=True)  # None = org-wide
    case_ids: Mapped[list[Any]] = mapped_column(default=list)
    created_by: Mapped[str] = mapped_column(String(100), default="athena")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=now, onupdate=now)
    review_at: Mapped[datetime | None] = mapped_column(DateTime)
    # Added by migrations/0201 (PRD R5, R6). products.id, like cases.product_id: the product the entry belongs to. Every new
    # entry has one (KnowledgeStore.add); None only on older entries nobody has placed yet (Knowledge → Unassigned, Admins).
    product_id: Mapped[str | None] = mapped_column(String(40), index=True)
    # public | internal. Internal entries (internal KB, trust: internal sources) are never quoted to customers.
    visibility: Mapped[str | None] = mapped_column(String(16), default="public")
    derived_from: Mapped[list[Any] | None] = mapped_column(JSON, default=list)  # the entries this one was extracted from


class AgentRun(Base):
    __tablename__ = "agent_runs"
    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("run"))
    case_id: Mapped[str | None] = mapped_column(String(40), index=True)
    incident_id: Mapped[str | None] = mapped_column(String(40))
    origin: Mapped[str] = mapped_column(String(32))  # proactive | acp | cli | voice
    model: Mapped[str] = mapped_column(String(160), default="")  # provider · model that ran it
    task: Mapped[str] = mapped_column(Text)
    started_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime)
    stop_reason: Mapped[str | None] = mapped_column(String(32))
    input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    tool_calls: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str] = mapped_column(Text, default="")


class KV(Base):
    """Small durable state: connector cursors, page snapshots, last briefing date."""

    __tablename__ = "kv"
    namespace: Mapped[str] = mapped_column(String(100), primary_key=True)
    key: Mapped[str] = mapped_column(String(300), primary_key=True)
    value: Mapped[Any] = mapped_column(JSON)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=now, onupdate=now)


class Product(Base):
    """A product the team supports. Seeded from `products:` in athena.yaml; onboarding (PRD R5) fills in `settings`."""

    __tablename__ = "products"  # created by migrations/0002_products.py
    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("prd"))
    slug: Mapped[str] = mapped_column(String(100), unique=True)
    name: Mapped[str] = mapped_column(String(200), default="")
    settings: Mapped[dict[str, Any]] = mapped_column(default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    # Added by migrations/0201 (PRD R5, R6, R20). Onboarding proposes them; a lead approves.
    description: Mapped[str | None] = mapped_column(Text, default="")
    signature: Mapped[str | None] = mapped_column(Text, default="")  # how customer messages about it are signed
    tone: Mapped[str | None] = mapped_column(Text, default="")
    categories: Mapped[list[Any] | None] = mapped_column(JSON, default=list)  # triage categories
    style_profile: Mapped[dict[str, Any] | None] = mapped_column(JSON, default=dict)  # learned from edits (R20)
    brief: Mapped[str | None] = mapped_column(Text, default="")  # the onboarding brief; every claim cites a knowledge id
    brief_meta: Mapped[dict[str, Any] | None] = mapped_column(JSON, default=dict)
    onboarded_at: Mapped[datetime | None] = mapped_column(DateTime)
    # Added by migrations/1702 (issue #177): the team's standing rules for replies, edited directly by a Lead or Admin
    # (product_voice.save_rules), never by an onboarding proposal. The meta keeps who saved them and the texts replaced.
    reply_rules: Mapped[str | None] = mapped_column(Text, default="")
    reply_rules_meta: Mapped[dict[str, Any] | None] = mapped_column(JSON, default=dict)


class TeamMember(Base):
    """A person who said "Hello Athena" in a DM: where to reach them, their hours, and how much they want to hear."""

    __tablename__ = "team_members"  # created by migrations/0101_team_chat.py
    __table_args__ = (UniqueConstraint("surface", "chat_user_id", name="uq_team_member_chat_user"),)
    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("tm"))
    principal_id: Mapped[str | None] = mapped_column(String(100), index=True)  # athena.identity; None until linked
    surface: Mapped[str] = mapped_column(String(16))  # slack | mattermost | telegram
    connector: Mapped[str] = mapped_column(String(64), default="")  # the connector whose bot they talk to
    chat_user_id: Mapped[str] = mapped_column(String(100))
    dm_channel: Mapped[str] = mapped_column(String(100), default="")
    timezone: Mapped[str] = mapped_column(String(64), default="UTC")
    work_days: Mapped[list[Any]] = mapped_column(default=lambda: [0, 1, 2, 3, 4])  # datetime.weekday(): Monday is 0
    work_start: Mapped[str] = mapped_column(String(5), default="09:00")  # local HH:MM
    work_end: Mapped[str] = mapped_column(String(5), default="18:00")
    briefing_time: Mapped[str] = mapped_column(String(5), default="09:00")
    notify_level: Mapped[str] = mapped_column(String(16), default="important")  # all | important | briefing
    paused_until: Mapped[datetime | None] = mapped_column(DateTime)
    opted_in_at: Mapped[datetime | None] = mapped_column(DateTime)  # None: not opted in, so never messaged first
    setup: Mapped[dict[str, Any]] = mapped_column(default=dict)  # progress through the DM setup
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=now, onupdate=now)


class QuestLog(Base):
    """One quest on one person's day. Points and streaks are computed from these rows."""

    __tablename__ = "quest_log"  # created by migrations/0101_team_chat.py
    __table_args__ = (UniqueConstraint("principal_id", "day", "quest_key", name="uq_quest_once_per_day"),)
    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("qst"))
    principal_id: Mapped[str] = mapped_column(String(100), index=True)
    day: Mapped[str] = mapped_column(String(10), index=True)  # the person's local date, YYYY-MM-DD
    quest_key: Mapped[str] = mapped_column(String(200))  # e.g. approve:drf_123:r2
    kind: Mapped[str] = mapped_column(String(32))  # approval | sla | followup | knowledge
    title: Mapped[str] = mapped_column(String(500), default="")
    ref: Mapped[str | None] = mapped_column(String(100))  # the draft, case, or knowledge entry it is about
    points: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(16), default="open")  # open | done | snoozed | expired
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    done_at: Mapped[datetime | None] = mapped_column(DateTime)


class SchemaMigration(Base):
    """Which migrations/ files have run on this database."""

    __tablename__ = "schema_migrations"
    id: Mapped[str] = mapped_column(String(100), primary_key=True)  # the file name without .py, e.g. 0101_team_chat
    applied_at: Mapped[datetime] = mapped_column(DateTime, default=now)


_TRANSACTION: ContextVar[tuple[Database, Session] | None] = ContextVar("athena_transaction", default=None)


class Database:
    def __init__(self, url: str):
        self.url = url
        self.is_sqlite = url.startswith("sqlite")
        kwargs: dict[str, Any] = {}
        if self.is_sqlite:
            kwargs["connect_args"] = {"check_same_thread": False}
        self.engine = create_engine(url, **kwargs)
        if self.is_sqlite:
            event.listen(self.engine, "connect", _sqlite_pragmas)
        self._sessions = sessionmaker(self.engine, expire_on_commit=False)

    def create_all(self) -> None:
        """Create the base tables, then run any migrations/ files this database hasn't had yet."""
        from . import migrations

        owned = migrations.owned_tables()
        Base.metadata.create_all(self.engine, tables=[t for t in Base.metadata.sorted_tables if t.name not in owned])
        migrations.run(self)
        if self.is_sqlite:
            with self.engine.begin() as conn:
                conn.execute(text("CREATE VIRTUAL TABLE IF NOT EXISTS knowledge_fts USING fts5(kid UNINDEXED, title, body, tokenize='porter unicode61')"))

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """Everything written inside, by whichever helper, is saved together or not at all: session() joins it. For a
        few quick writes; nothing slow or awaited belongs inside."""
        with self.session() as s:
            token = _TRANSACTION.set((self, s))
            try:
                yield
            finally:
                _TRANSACTION.reset(token)

    @contextmanager
    def session(self) -> Iterator[Session]:
        joined = _TRANSACTION.get()
        if joined is not None and joined[0] is self:
            yield joined[1]
            joined[1].flush()
            return
        s = self._sessions()
        try:
            yield s
            s.commit()
        except Exception:
            s.rollback()
            raise
        finally:
            s.close()

    def kv_get(self, namespace: str, key: str, default: Any = None) -> Any:
        with self.session() as s:
            row = s.get(KV, (namespace, key))
            return row.value if row else default

    def kv_set(self, namespace: str, key: str, value: Any) -> None:
        with self.session() as s:
            row = s.get(KV, (namespace, key))
            if row:
                row.value = value
            else:
                s.add(KV(namespace=namespace, key=key, value=value))

    def audit(self, org_id: str, actor: str, action: str, case_id: str | None = None, **detail: Any) -> None:
        with self.session() as s:
            s.add(AuditEvent(org_id=org_id, actor=actor, action=action, case_id=case_id, detail=detail))


def _sqlite_pragmas(dbapi_conn: Any, _record: Any) -> None:
    cur = dbapi_conn.cursor()
    cur.execute("PRAGMA journal_mode=WAL")
    cur.execute("PRAGMA foreign_keys=ON")
    cur.close()


# Tables kept in their own modules (one per area, so phases built in parallel don't collide).
# Tables kept in their own modules (one per area, so phases built in parallel don't collide).
from . import db_access, db_accounts, db_attachments, db_automation, db_backups, db_connectors, db_evals, db_feedback, db_flags, db_github, db_inbound, db_learning, db_ledger, db_mcp, db_pager, db_posting, db_queue, db_releases, db_sources, db_storage, db_techwatch, db_watch  # noqa: E402,F401,I001
