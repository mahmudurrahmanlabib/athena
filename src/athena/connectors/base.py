"""The connector contract. Every support tool plugs into Athena through these few methods."""

from __future__ import annotations

import logging
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from typing import TYPE_CHECKING, Any, ClassVar

import httpx

from ..tooling import Tool

if TYPE_CHECKING:
    from ..config import Config, ConnectorConfig
    from ..db import Database
    from ..events import InboundEvent

log = logging.getLogger("athena.connectors")

TOO_MANY = (420, 429)
WAIT_FIRST, WAIT_MOST = 60.0, 900.0  # seconds to leave a service alone when it doesn't say: doubled each time, up to this
WAIT_ASKED = 3600.0  # the most a service's own Retry-After is followed


def retry_after(value: str | None) -> float | None:
    """The seconds a Retry-After header asks for (a number, or a date), or None."""
    text = (value or "").strip()
    if not text:
        return None
    try:
        return max(0.0, float(text)) if text.replace(".", "", 1).isdigit() else max(0.0, parsedate_to_datetime(text).timestamp() - time.time())
    except (TypeError, ValueError, OverflowError):
        return None


@dataclass
class Delivery:
    """One approved outbound item, handed to the connector that owns the channel."""

    draft_id: str
    kind: str  # reply | info_request | followup | resolution | ack | community_reply | dev_issue | notice | action
    body: str
    idempotency_key: str
    thread_ref: str | None = None
    destination: str | None = None
    subject: str | None = None
    action: dict[str, Any] | None = None
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass
class WebhookReply:
    """A webhook answer for callers that expect more than the intake summary.

    Slack's url_verification wants its challenge back, and a modal closes on an empty 200. `body` None answers with
    an empty 200, a dict with JSON, a str with plain text.
    """

    body: dict[str, Any] | str | None = None
    events: list[InboundEvent] = field(default_factory=list)


class SendRefused(Exception):
    """The connector would not send this item (a guardrail said no). Nothing left Athena: the draft goes back to review."""


class SlowDown(SendRefused):
    """The service answered "too many requests" (429, or Crisp's 420): it did nothing with this one, so nothing was sent."""


class DeliveryUnknown(Exception):
    """The send may or may not have reached the customer, and the connector could not tell which. Never retried alone."""


@dataclass
class ConnectorContext:
    db: Database
    config: Config
    dispatcher: Any = None  # bound after wiring, for connectors that collect approvals (Telegram)
    identity: Any = None  # athena.identity.IdentityProvider, bound after wiring: who a chat user is
    runtime: Any = None  # the Athena instance, bound after wiring, for chat bots that answer questions and run commands


class Connector:
    type: ClassVar[str] = ""
    # intake | deliver | notify | approve | webhook | tools
    capabilities: ClassVar[frozenset[str]] = frozenset()
    # A connector type still behind a flag (config.FEATURES): configured instances stay off until `features.<name>: true`.
    feature: ClassVar[str | None] = None
    # False for public threads (marketplace Q&A): they get a real answer, never an automatic acknowledgment.
    auto_acknowledge: ClassVar[bool] = True
    # False: deliver() leaves the text for a person to send (a helpdesk draft), so nothing reaches the customer by itself
    reaches_customer: ClassVar[bool] = True
    # True where the helpdesk adds its own signature below every reply (FreeScout): drafts for it end with the closing
    # line and no name (product_voice.py). A connector's `adds_signature` setting overrides its kind.
    adds_signature: ClassVar[bool] = False
    # False: a send that may have reached the customer (Outbound "unknown") is never tried again, not even when a person
    # asks: this helpdesk can't say whether it holds the reply already, so a second try could email the customer twice.
    resends_unknown: ClassVar[bool] = True
    # True: a reply waits when the helpdesk can't say whether a teammate already answered, also one a person approved.
    must_confirm_unanswered: ClassVar[bool] = False
    # True: "too many requests" from this service raises SlowDown and pauses its polls (slowed()). Others handle it themselves.
    backs_off: ClassVar[bool] = False

    def __init__(self, name: str, settings: dict[str, Any], ctx: ConnectorContext):
        self.name = name
        self.settings = settings
        self.ctx = ctx
        self.poll_seconds = float(settings.get("poll_seconds", 60))
        self._last_poll = 0.0
        self._http: httpx.AsyncClient | None = None
        self._slow_until = 0.0  # monotonic: polls wait until then
        self._slow_times = 0
        self.calls = 0  # answers from the service not counted yet (connection_watch.py)

    # -- helpers --
    def setting(self, key: str, default: Any = None, *, required: bool = False) -> Any:
        value = self.settings.get(key, default)
        if required and value in (None, ""):
            raise ValueError(f"connector '{self.name}' ({self.type}) needs setting '{key}'")
        return value

    def require_held(self, thread_ref: Any, ctx: Any) -> None:
        """A conversation tool reads only a conversation Athena holds as a case on this connector, and one the person
        driving the run may see: a customer's message can't steer the model into another mailbox, product or team.
        A run on a case (a draft run included, whatever started it) reaches only that case's conversation and the same
        customer's other conversations about the same product."""
        from sqlalchemy import or_, select

        from ..db import Case
        from ..scope import Scope
        from ..tools import tool_scope

        ref = str(thread_ref or "").strip()
        with self.ctx.db.session() as s:
            cases = list(s.scalars(select(Case).where(Case.org_id == self.ctx.config.organization_id, Case.thread_ref == ref,
                                                      or_(Case.source == self.name, Case.connector == self.name))))
            own = s.get(Case, ctx.case_id) if getattr(ctx, "case_id", None) else None
        if getattr(ctx, "case_id", None):
            cases = [c for c in cases if own is not None and (c.id == own.id or (
                own.customer_id is not None and c.customer_id == own.customer_id and c.product_id == own.product_id))]
        scope = tool_scope(self.ctx.runtime, ctx) if self.ctx.runtime is not None else Scope(None)
        if not ref or not any(scope.allows_case(c) for c in cases):
            raise ValueError(f"conversation {ref or '?'} isn't one of your cases on {self.name}")

    def webhook_secret(self, key: str = "webhook_secret") -> str:
        """The secret a webhook must prove it knows. No secret set means no webhook: the caller gets 401."""
        secret = self.setting(key)
        if not secret:
            raise PermissionError(f"connector '{self.name}' has no {key.replace('_', ' ')}: set one before using its webhook")
        return str(secret)

    @property
    def http(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient(timeout=30.0, headers={"User-Agent": "Athena-Support/0.1"})
        if self.backs_off and self._answered not in self._http.event_hooks["response"]:
            hooks = self._http.event_hooks
            self._http.event_hooks = {**hooks, "response": [*hooks["response"], self._answered]}
        return self._http

    async def _answered(self, r: httpx.Response) -> None:
        self.calls += 1
        if r.status_code not in TOO_MANY:
            if r.is_success and not self.slowed():
                self._slow_times = 0
            return
        asked = retry_after(r.headers.get("retry-after"))
        wait = min(asked, WAIT_ASKED) if asked is not None else min(WAIT_FIRST * 2 ** min(self._slow_times, 10), WAIT_MOST)
        self._slow_times += 1
        self._slow_until = max(self._slow_until, time.monotonic() + max(wait, 1.0))
        log.warning("%s: too many requests (%s), polling again in %d s", self.name, r.status_code, wait)
        raise SlowDown(f"{BRANDS.get(self.type, self.type)} is limiting how often Athena may ask; try again in "
                       f"{max(1, round(wait / 60))} min")

    def slowed(self) -> bool:
        """The service said "too many requests" and its wait isn't over."""
        return time.monotonic() < self._slow_until

    def daily_limit(self) -> int | None:
        """The requests a day the service allows this connection, when known (connection_watch.py warns before it)."""
        return None

    def cursor(self, key: str, default: Any = None) -> Any:
        return self.ctx.db.kv_get(f"connector:{self.name}", key, default)

    def save_cursor(self, key: str, value: Any) -> None:
        self.ctx.db.kv_set(f"connector:{self.name}", key, value)

    # -- links back to the conversation (round 10, D5) --
    def url_for(self, thread_ref: str) -> str | None:
        """The address of the conversation in the tool it lives in, for people to open (FreeScout's ticket, a Crisp
        chat). None when the connector has no page for it."""
        return None

    def link_label(self, thread_ref: str, number: str | None = None) -> str:
        """How a case reference reads next to its link: FreeScout's `#12345`, "Crisp chat"."""
        return f"#{number}" if number else f"Open in {self.type}"

    def poll_due(self) -> bool:
        return "intake" in self.capabilities and not self.slowed() and time.monotonic() - self._last_poll >= self.poll_seconds

    def mark_polled(self) -> None:
        self._last_poll = time.monotonic()

    # -- lifecycle --
    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        if self._http is not None:
            await self._http.aclose()
            self._http = None

    # -- the contract --
    async def poll(self) -> list[InboundEvent]:
        return []

    async def deliver(self, d: Delivery) -> str:
        raise NotImplementedError(f"connector '{self.name}' ({self.type}) cannot deliver '{d.kind}'")

    async def after_sent(self, d: Delivery) -> str | None:
        """Right after `d` was delivered and recorded: anything extra the helpdesk should keep about it. Best effort: the
        dispatcher audits a failure and the delivery stands. Returns a reference to what was added, or None."""
        return None

    async def notify(self, text: str, *, draft: dict[str, Any] | None = None, case: dict[str, Any] | None = None,
                     kind: str | None = None) -> None:
        """Tell the team. `draft` asks for an approval. `case` (Dispatcher.case_brief) and `kind` (dispatch.NOTICE_KINDS)
        let the connector route and thread the notice. Connectors whose notify() predates them still get called."""
        return None

    async def ingested(self, events: list[InboundEvent]) -> None:
        """After a poll: these events are stored, so the source may forget them (the mail connector marks them Seen)."""
        return None

    async def handle_webhook(self, body: bytes, headers: Mapping[str, str]) -> list[InboundEvent] | WebhookReply:
        raise NotImplementedError(f"connector '{self.name}' ({self.type}) has no webhook")

    def tools(self) -> list[Tool]:
        return []

    async def test(self, *, send: bool = False) -> Any:
        """Test connection (PRD R1): a cheap read-only call proving the settings work, as connector_tests.TestResult.
        `send` also posts a test message where that's the only check (incoming webhooks). Override for custom types."""
        from ..connector_tests import run

        return await run(self, send=send)


REGISTRY: dict[str, type[Connector]] = {}


# How the tools a conversation lives in are named on screen (case links).
BRANDS = {"freescout": "FreeScout", "freescout_mcp": "FreeScout", "crisp": "Crisp", "chatwoot": "Chatwoot",
          "discord": "Discord"}


def register(cls: type[Connector]) -> type[Connector]:
    REGISTRY[cls.type] = cls
    return cls


class ConnectorSet:
    def __init__(self, configs: list[ConnectorConfig], ctx: ConnectorContext):
        self.ctx = ctx
        self._by_name: dict[str, Connector] = {}
        self.gated: dict[str, str] = {}  # configured connectors left off by a feature flag: name -> flag
        for cfg in configs:
            if not cfg.enabled:
                continue
            cls = REGISTRY.get(cfg.type)
            if cls is None:
                raise ValueError(f"unknown connector type '{cfg.type}'. Known: {', '.join(sorted(REGISTRY))}")
            name = cfg.name or cfg.type
            if cls.feature and not ctx.config.feature(cls.feature):
                log.warning("connector %s (%s) is off until `features: {%s: true}` in athena.yaml", name, cfg.type, cls.feature)
                self.gated[name] = cls.feature
                continue
            if name in self._by_name:
                raise ValueError(f"duplicate connector name '{name}'")
            self._by_name[name] = cls(name, cfg.settings, ctx)

    def add(self, connector: Connector) -> None:
        self._by_name[connector.name] = connector

    def remove(self, name: str) -> Connector | None:
        """Take a connector out (a database connector was changed or deleted); the caller stops it."""
        return self._by_name.pop(name, None)

    def get(self, name: str | None) -> Connector | None:
        return self._by_name.get(name) if name else None

    def all(self) -> list[Connector]:
        return list(self._by_name.values())

    def case_link(self, case: Any) -> dict[str, str] | None:
        """Round 10 (D5): where a case's conversation lives, for people to open: {"url", "label", "title"}, or None.
        `case` is a Case or a dict with connector, source, thread_ref and external_number (or number)."""
        def field(name: str) -> Any:
            return case.get(name) if isinstance(case, dict) else getattr(case, name, None)

        ref = field("thread_ref")
        if not ref:
            return None
        conn = self.get(field("connector")) or self.get(field("source"))
        if conn is None:
            return None
        try:
            url = conn.url_for(str(ref))
        except Exception:  # noqa: BLE001 - a link is a convenience; never let it break a page
            url = None
        if not url:
            return None
        number = field("external_number") or field("number")
        brand = BRANDS.get(conn.type, conn.type.replace("_", " ").title())
        return {"url": url, "label": conn.link_label(str(ref), str(number) if number else None), "title": f"Open in {brand}"}

    def with_capability(self, capability: str) -> list[Connector]:
        return [c for c in self._by_name.values() if capability in c.capabilities]

    async def start(self) -> None:
        for c in self.all():
            try:
                await c.start()
            except Exception:
                log.exception("connector %s failed to start", c.name)

    async def stop(self) -> None:
        for c in self.all():
            try:
                await c.stop()
            except Exception:
                log.exception("connector %s failed to stop", c.name)
