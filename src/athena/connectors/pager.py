"""L5: Athena calls (sprint task J, issue #99). Reach a person urgently, up a ladder, until someone acknowledges.

A page goes to one person at a time, in the order of the product's ladder (`pager.products.<slug>.ladder`, else
`pager.ladder`): on-call, then backup, then lead. Each person is reached on every backend that is set:
- Slack or Mattermost: an urgent DM with an "I've got it" button (always, when a chat bot knows them); the first person
  also gets @channel in the product's alert channel;
- Telegram: the same in their own chat with the bot, when their Telegram id is known (reviewers.telegram_id);
- a phone call: Twilio (press any key to acknowledge) or an ElevenLabs agent that reads the page out;
- PagerDuty Events v2 (one incident per page, acknowledged with it).

Nobody acknowledges within `pager.repeat_minutes`: the next person is paged, round after round (`pager.rounds`), and
when the ladder is used up the whole team is told. An acknowledgment stops it. Every page and ack is audited and noted
on the case.

L5 means a call, not two reviewers (owner decision 2026-12-08). When an L5 action waits for approval, the pager reaches
a person (`pager.page_l5`), and that person approves it; the action never runs without them (policy.restricted_reviewers).
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
from collections.abc import Callable
from datetime import datetime, timedelta
from html import escape
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode

import httpx
from sqlalchemy import select

from ..db import Case, Message, now
from ..db_pager import Page
from ..policy import Level
from ..products import ProductStore
from ..redact import forget_known
from ..tooling import Tool, ToolContext, schema

if TYPE_CHECKING:
    from ..db import Draft
    from ..runtime import Athena

log = logging.getLogger("athena.pager")

ACK_ACTION = "athena_page_ack"  # the "I've got it" button on a page DM
TWILIO_URL = "https://api.twilio.com/2010-04-01"
ELEVENLABS_URL = "https://api.elevenlabs.io/v1/convai/twilio/outbound-call"
PAGERDUTY_URL = "https://events.pagerduty.com/v2/enqueue"


class PageError(ValueError):
    pass


class Pager:
    def __init__(self, athena: Athena, *, transport: httpx.AsyncBaseTransport | None = None,
                 clock: Callable[[], datetime] = now):
        self.athena = athena
        self.db = athena.db
        self.config = athena.config
        self.transport = transport  # tests: httpx.MockTransport
        self.clock = clock
        # Alone mode (coverage.py, wired by the runtime) answers "is nobody on shift for this product?"; None while
        # features.off_hours is off, and then pager.page_l5 "alone" pages nobody.
        self.alone: Callable[[str | None], bool | None] = lambda product_id: None

    @property
    def cfg(self) -> Any:
        return self.config.pager

    @property
    def enabled(self) -> bool:
        return self.config.feature("pager")

    # ----- who is on the ladder ---------------------------------------------------------

    def ladder_for(self, product_id: str | None) -> tuple[list[str], str | None]:
        """(person ids, alert channel) for a product: its own ladder, else the default one."""
        own = None
        if product_id:
            product = ProductStore(self.db).get(product_id)
            if product is not None:
                own = self.cfg.products.get(product.slug) or self.cfg.products.get(product.name)
        ladder = [p for p in ((own.ladder if own and own.ladder else None) or self.cfg.ladder) if p]
        return ladder, (own.alert_channel if own else None)

    # ----- paging -----------------------------------------------------------------------

    async def page(self, case_id: str | None, reason: str, *, actor: str, draft_id: str | None = None,
                   product_id: str | None = None) -> Page:
        """Start a page (or return the one already open on this case) and reach the first person now."""
        if not self.enabled:
            raise PageError("the pager is off (features.pager)")
        reason = (reason or "").strip()[:1000] or "urgent: a person is needed now"
        with self.db.session() as s:
            case = s.get(Case, case_id) if case_id else None
            if case_id and case is None:
                raise PageError(f"unknown case {case_id}")
            product_id = product_id or (case.product_id if case else None)
            if case_id:
                open_page = s.scalars(select(Page).where(Page.case_id == case_id, Page.status == "open")).first()
                if open_page is not None:
                    return open_page
            ladder, _ = self.ladder_for(product_id)
            if not ladder:
                raise PageError("nobody is on the pager ladder (pager.ladder, or pager.products.<slug>.ladder)")
            page = Page(org_id=self.config.organization_id, case_id=case_id, draft_id=draft_id, product_id=product_id,
                        reason=reason, ladder=ladder, created_by=actor, created_at=self.clock())
            s.add(page)
            s.flush()
            page_id = page.id
        self.db.audit(self.config.organization_id, actor, "page.started", case_id, page_id=page_id, reason=reason[:300],
                      ladder=ladder, draft_id=draft_id)
        await self._advance(page_id, self.clock())
        with self.db.session() as s:
            return s.get(Page, page_id)

    async def tick(self, at: datetime | None = None) -> int:
        """Page the next person on every open page nobody acknowledged in time. Returns how many were paged."""
        if not self.enabled:
            return 0
        at = at or self.clock()
        with self.db.session() as s:
            due = [p.id for p in s.scalars(select(Page).where(Page.status == "open", Page.next_at.is_not(None), Page.next_at <= at))]
        for page_id in due:
            await self._advance(page_id, at)
        return len(due)

    async def _advance(self, page_id: str, at: datetime) -> None:
        with self.db.session() as s:
            page = s.get(Page, page_id)
            if page is None or page.status != "open":
                return
            ladder = list(page.ladder or [])
            if page.step >= len(ladder) * self.cfg.rounds:
                page.status, page.next_at = "exhausted", None
                exhausted = True
            else:
                exhausted = False
                person = ladder[page.step % len(ladder)]
                first = page.step == 0
                page.step += 1
                page.next_at = at + timedelta(minutes=self.cfg.repeat_minutes)
            snapshot = {"id": page.id, "case_id": page.case_id, "reason": page.reason, "product_id": page.product_id,
                        "step": page.step, "ladder": ladder, "draft_id": page.draft_id}
        if exhausted:
            self.db.audit(self.config.organization_id, "pager", "page.exhausted", snapshot["case_id"], page_id=page_id)
            self._note(snapshot["case_id"], f"Nobody acknowledged page {page_id} after {self.cfg.rounds} round(s) of the ladder.")
            await self.athena.dispatcher.notify_team(
                f"URGENT, nobody answered the page: {snapshot['reason']} (page {page_id}). Someone please take it.",
                case=snapshot["case_id"], kind="page")
            return
        channels = await self._reach(snapshot, person, first=first)
        with self.db.session() as s:
            page = s.get(Page, page_id)
            page.attempts = [*(page.attempts or []), {"person": person, "at": at.isoformat(), "channels": channels}]
        self.db.audit(self.config.organization_id, "pager", "page.sent", snapshot["case_id"], page_id=page_id, person=person,
                      step=snapshot["step"], channels=channels)
        words = ", ".join(f"{k}: {v}" for k, v in channels.items()) or "no channel could reach them"
        self._note(snapshot["case_id"], f"Paged {person} ({words}): {snapshot['reason']}")

    async def ack(self, page_id: str, person: str, *, via: str) -> str:
        """Someone has it: the page stops. Only a person Athena knows acknowledges."""
        if self.athena.identity.get(person) is None:
            raise PageError("only a person Athena knows can acknowledge a page")
        with self.db.session() as s:
            page = s.get(Page, page_id)
            if page is None:
                raise PageError("no such page")
            if page.status != "open":
                return f"Page {page_id} is already {page.status}" + (f" by {page.acked_by}." if page.acked_by else ".")
            page.status, page.acked_by, page.acked_at, page.next_at = "acked", person, self.clock(), None
            case_id, draft_id = page.case_id, page.draft_id
        self.db.audit(self.config.organization_id, person, "page.acked", case_id, page_id=page_id, via=via)
        self._note(case_id, f"{person} acknowledged page {page_id} ({via}).")
        if self.cfg.pagerduty_routing_key:
            await self._pagerduty(page_id, "acknowledge", "")
        tail = f" The L5 action waits for your approval (draft {draft_id})." if draft_id else ""
        return f"Thanks, {person}: you have page {page_id}. Nobody else will be paged.{tail}"

    def _note(self, case_id: str | None, text: str) -> None:
        if not case_id:
            return
        with self.db.session() as s:
            if s.get(Case, case_id) is not None:
                s.add(Message(case_id=case_id, direction="internal", author="pager", body=text))

    # ----- reaching one person ----------------------------------------------------------

    async def _reach(self, page: dict[str, Any], person: str, *, first: bool) -> dict[str, str]:
        """Every backend that is set, each one's failure kept to itself. {backend: "sent" | "error: ..." | "no number"}."""
        out: dict[str, str] = {}
        for name, run in (("chat", lambda: self._chat(page, person, first)), ("phone", lambda: self._phone(page, person)),
                          ("pagerduty", lambda: self._pagerduty(page["id"], "trigger", page["reason"]) if first else None)):
            try:
                said = await run()
            except Exception as e:  # noqa: BLE001 - one backend down must never stop the others
                log.warning("page %s via %s failed: %s", page["id"], name, e)
                said = f"error: {forget_known(f'{type(e).__name__}: {e}')[:200]}"
            if said:
                out[name] = said
        return out

    def _text(self, page: dict[str, Any]) -> str:
        where = f" on {page['case_id']}" if page.get("case_id") else ""
        level = " (L5)" if page.get("draft_id") else ""  # a page about a ticket isn't an L5 action waiting for approval
        return f"URGENT{level}{where}: {page['reason']}"

    async def _chat(self, page: dict[str, Any], person: str, first: bool) -> str | None:
        """One DM per chat surface, however many connectors of it there are (the next one is tried when one fails), and
        on the first page one @channel per channel. What failed is only reported when nothing reached them."""
        from .chat_bot import Button, ChatBot, Row
        from .telegram import Telegram

        who = self.athena.identity.get(person)
        if who is None:
            return "unknown person"
        sent: list[str] = []
        failed: list[Exception] = []
        reached: set[Any] = set()  # a surface whose DM went out, or (surface, channel) that was shouted in

        async def once(key: Any, words: str, post: Any) -> None:
            if key in reached:
                return
            try:
                await post()
            except Exception as e:  # noqa: BLE001 - one chat down must not keep the page from the others
                log.warning("page %s: %s failed: %s", page["id"], words, forget_known(str(e))[:200])
                failed.append(e)
                return
            reached.add(key)
            sent.append(words)

        _, alert_channel = self.ladder_for(page.get("product_id"))
        ask = self._text(page) + "\nPress \"I've got it\" to stop the page."
        for bot in self.athena.connectors.all():
            if isinstance(bot, Telegram):
                if chat := who.chat_id("telegram"):  # their own chat with the bot has their user id
                    await once("telegram", "telegram DM", lambda bot=bot, chat=chat: bot.send_page(chat, ask, page["id"]))
                continue
            if not isinstance(bot, ChatBot):
                continue
            rows = [Row("", [Button("I've got it", ACK_ACTION, page["id"], style="primary")])]
            if target := self._dm_target(bot, who):
                await once(bot.surface, f"{bot.surface} DM",
                           lambda bot=bot, target=target, rows=rows: bot.post(target, bot.markup(bot.escape(ask)), rows=rows))
            if first and (channel := bot.page_channel(alert_channel)):
                shout = "<!channel>" if bot.surface == "slack" else "@channel"
                text = f"{shout} " + bot.markup(bot.escape(f"{self._text(page)} Paging {who.display_name}."))
                await once((bot.surface, channel), f"{bot.surface} @channel",
                           lambda bot=bot, channel=channel, text=text, rows=rows: bot.post(channel, text, rows=rows))
        if failed and not sent:
            raise failed[0]
        return ", ".join(sent) or None

    def _dm_target(self, bot: Any, who: Any) -> str | None:
        """Where a DM to this person goes on this bot: Slack posts to a user id; elsewhere, their Hello Athena DM."""
        from ..db import TeamMember

        if bot.surface == "slack" and who.slack_user_id:
            return who.slack_user_id
        with self.db.session() as s:
            member = s.scalars(select(TeamMember).where(TeamMember.principal_id == who.id, TeamMember.surface == bot.surface,
                                                        TeamMember.dm_channel != "")).first()
            return member.dm_channel if member else None

    def _http(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(timeout=15.0, transport=self.transport, follow_redirects=False)

    async def _phone(self, page: dict[str, Any], person: str) -> str | None:
        if self.cfg.phone == "none":
            return None
        number = str(self.cfg.phones.get(person) or "").strip()
        if not number:
            return "no number"
        if self.cfg.phone == "twilio":
            sid, token, caller = self.cfg.twilio_account_sid, self.cfg.twilio_auth_token, self.cfg.twilio_from
            if not (sid and token and caller):
                return "error: Twilio isn't set up (pager.twilio_*)"
            ack_url = f"{self.config.web.public_url.rstrip('/')}/webhooks/pager/{page['id']}/ack?" + urlencode(
                {"person": person, "t": self.ack_token(page["id"], person)})
            twiml = (f'<Response><Gather numDigits="1" action="{escape(ack_url)}" method="POST" timeout="10">'
                     f"<Say>{escape(self._text(page))}. Press any key to take it.</Say></Gather>"
                     "<Say>Nobody pressed a key. Athena will page the next person.</Say></Response>")
            async with self._http() as http:
                r = await http.post(f"{TWILIO_URL}/Accounts/{sid}/Calls.json", auth=(sid, token),
                                    data={"To": number, "From": caller, "Twiml": twiml})
            r.raise_for_status()
            return "called (Twilio)"
        key, agent, line = self.cfg.elevenlabs_api_key, self.cfg.elevenlabs_agent_id, self.cfg.elevenlabs_phone_number_id
        if not (key and agent and line):
            return "error: ElevenLabs isn't set up (pager.elevenlabs_*)"
        async with self._http() as http:
            r = await http.post(ELEVENLABS_URL, headers={"xi-api-key": key}, json={
                "agent_id": agent, "agent_phone_number_id": line, "to_number": number,
                "conversation_initiation_client_data": {"dynamic_variables": {
                    "reason": page["reason"][:500], "case_id": page.get("case_id") or "", "page_id": page["id"]}}})
        r.raise_for_status()
        return "called (ElevenLabs)"

    async def _pagerduty(self, page_id: str, action: str, reason: str) -> str | None:
        key = self.cfg.pagerduty_routing_key
        if not key:
            return None
        body: dict[str, Any] = {"routing_key": key, "event_action": action, "dedup_key": f"athena-{page_id}"}
        if action == "trigger":
            body["payload"] = {"summary": f"Athena L5: {reason}"[:1024], "source": "athena", "severity": "critical"}
        async with self._http() as http:
            r = await http.post(PAGERDUTY_URL, json=body)
        r.raise_for_status()
        return "triggered" if action == "trigger" else "acknowledged"

    # ----- phone acknowledgment ---------------------------------------------------------

    def _secret(self) -> bytes:
        value = self.db.kv_get("pager", "ack_secret")
        if not value:
            value = secrets.token_hex(32)
            self.db.kv_set("pager", "ack_secret", value)
        return str(value).encode()

    def ack_token(self, page_id: str, person: str) -> str:
        """What a phone acknowledgment URL carries, so only the call Athena placed can acknowledge for that person."""
        return hmac.new(self._secret(), f"{page_id}:{person}".encode(), hashlib.sha256).hexdigest()[:32]

    def ack_token_ok(self, page_id: str, person: str, token: str) -> bool:
        return hmac.compare_digest(self.ack_token(page_id, person), str(token or ""))

    # ----- L5 actions and the tool ------------------------------------------------------

    def should_page(self, product_id: str | None) -> bool:
        mode = self.cfg.page_l5
        if not self.enabled or mode == "never":
            return False
        return mode == "always" or bool(self.alone(product_id))

    async def on_review(self, draft: Draft) -> bool:
        """An L5 action now waits for a person: page one (dispatcher.on_review). Never schedules a send."""
        if draft.required_level < Level.RESTRICTED:
            return False
        product_id = None
        if draft.case_id:
            with self.db.session() as s:
                case = s.get(Case, draft.case_id)
                product_id = case.product_id if case else None
        if not self.should_page(product_id):
            return False
        try:
            await self.page(draft.case_id, f"An L5 action waits for your approval: {draft.body[:300]}", actor="pager",
                            draft_id=draft.id, product_id=product_id)
        except PageError as e:
            log.warning("could not page for L5 draft %s: %s", draft.id, e)
        return False

    def tools(self) -> list[Tool]:
        async def page_person(i: dict[str, Any], ctx: ToolContext) -> Any:
            page = await self.page(str(i["case_id"]), str(i.get("reason") or ""), actor=ctx.actor or "athena")
            ladder = list(page.ladder or [])
            return (f"Page {page.id} is {page.status}; {ladder[(page.step - 1) % len(ladder)] if page.step else ladder[0]} "
                    f"was reached. The next person is paged every {self.cfg.repeat_minutes:g} minutes until someone "
                    "acknowledges. Don't page again for this case.")

        return [Tool("page_person", "L5: reach a person urgently by call and pager, up the product's on-call ladder, for a "
                     "risk of data loss, exposed credentials or a security problem that can't wait. Nothing else.",
                     schema({"case_id": {"type": "string"}, "reason": {"type": "string",
                             "description": "One line the person hears on the phone: what is at risk."}}, ["case_id", "reason"]),
                     page_person, Level.TEMPLATED, "other")]
