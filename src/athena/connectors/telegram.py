"""Telegram: team alerts, one-tap approvals (verified server-side), and optional customer chat."""

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import urlsplit

from ..db import Case
from ..events import InboundEvent
from .base import Connector, Delivery, register
from .routing import Routes

log = logging.getLogger("athena.telegram")


def web_address(url: str) -> bool:
    """A link Telegram takes on a button. It refuses the whole message for a local one (http://localhost:8080)."""
    parts = urlsplit(url or "")
    return parts.scheme in ("http", "https") and "." in (parts.hostname or "")


@register
class Telegram(Connector):
    type = "telegram"
    capabilities = frozenset({"intake", "notify", "approve", "deliver"})

    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self.poll_seconds = float(self.settings.get("poll_seconds", 5))
        self.routes = Routes(self, "chat_id")

    @property
    def api(self) -> str:
        return f"https://api.telegram.org/bot{self.setting('bot_token', required=True)}"

    @property
    def team_chats(self) -> list[int]:
        return [int(c) for c in self.setting("team_chat_ids", [])]

    async def _call(self, method: str, **payload: Any) -> Any:
        payload = {k: v for k, v in payload.items() if v is not None}  # Telegram refuses a null reply_markup
        r = await self.http.post(f"{self.api}/{method}", json=payload)
        try:
            data = r.json()
        except ValueError:
            data = {}
        if r.is_error or not data.get("ok"):
            # Telegram's own reason ("chat not found", "bot was blocked by the user", ...), never the URL: it holds the
            # bot token, and httpx would put it in the error and so in the log.
            reason = data.get("description") or f"HTTP {r.status_code}"
            chat = payload.get("chat_id")
            raise RuntimeError(f"Telegram {method}{f' to chat {chat}' if chat is not None else ''}: {reason}")
        return data.get("result")

    async def notify(self, text: str, *, draft: dict[str, Any] | None = None, case: dict[str, Any] | None = None,
                     kind: str | None = None) -> None:
        """Every team chat (or the routed one) hears it. A chat that refuses it doesn't stop the others; only when every
        chat refused it does this raise, so the dispatcher keeps the notice and tries again later."""
        from .chat_bot import CLOSE_KINDS, TICKET_TOO_LONG, private

        # Like Slack and Mattermost: the team chat sees the case, not the customer's email address or phone number.
        if draft is None and case and case.get("judgments"):  # features.jev_supervisor
            text += f"\n{case['judgments']}"
        text = private(text)
        markup = None
        if draft:
            raw = private(draft["body"])
            body = raw if len(raw) < 2500 else raw[:2500] + "…"
            title = private(str(draft.get("case_title") or draft.get("case_id") or "-"))
            note = private(str(draft.get("internal_summary") or "-"))
            from .. import verification

            checked = verification.card_line(draft.get("verification"))  # the claim check (features.draft_verification)
            note += f"\n{private(checked)}" if checked else ""
            note += f"\nWritten by: {draft['model']}" if draft.get("model") else ""  # features.model_routing
            note += f"\n{draft['judgments']}" if draft.get("judgments") else ""  # features.jev_supervisor
            # Issue 178: what Approve does to the ticket goes above the reviewer note, which has no length limit, so the
            # message's cut can't take it while the buttons stay.
            ticket = f"Ticket: {draft['ticket_line']}\n" if draft.get("ticket_line") else ""
            text = f"{text}\n\nCase: {title}\n{ticket}Reviewer note: {note}\n\n---\n{body}\n---\n{draft['console_url']}"
            if (link := draft.get("case_link")) and str(link.get("url") or "").startswith("http"):  # round 10
                text += f"\n{link.get('title') or 'Open'} {link.get('label') or ''}: {link['url']}"
            from .chat_bot import approval_key

            key = approval_key(draft)  # a:drf_…:rev:hash16 stays inside Telegram's 64 bytes
            approve = {"text": f"✅ {draft.get('approve_label') or 'Approve'}", "callback_data": f"a:{key}"}
            if ticket and ticket.rstrip("\n") not in text[:4000]:  # issue 178: no Approve for a ticket change the cut hides
                approve = None
                text = f"{TICKET_TOO_LONG} {draft['console_url']}\n\n{text}"
            markup = {"inline_keyboard": [[b for b in (approve, {"text": "✖️ Reject", "callback_data": f"r:{key}"}) if b]]}
            if web_address(draft["console_url"]):  # as on Slack's card: editing happens in the console
                markup["inline_keyboard"].append([{"text": "✏️ Edit in console", "url": draft["console_url"]}])
        elif case and (link := case.get("link")) and str(link.get("url") or "").startswith("http"):  # round 10
            text += f"\n{link.get('title') or 'Open'} {link.get('label') or ''}: {link['url']}"
        if markup is None and case and case.get("id") and kind in CLOSE_KINDS:
            markup = {"inline_keyboard": [[{"text": "Close", "callback_data": f"c:{case['id']}"}]]}
        picked = self.routes.pick(case, kind)
        chats = [int(picked)] if picked else self.team_chats
        failed: dict[int, str] = {}
        for chat in chats:
            try:
                await self._call("sendMessage", chat_id=chat, text=text[:4000], reply_markup=markup,
                                 link_preview_options={"is_disabled": True})
            except Exception as e:  # noqa: BLE001  (one bad chat id must not keep the notice from the other chats)
                failed[chat] = str(e)
                log.warning("Telegram notice to chat %s failed: %s", chat, e)
        if chats and len(failed) == len(chats):
            reasons = "; ".join(dict.fromkeys(failed.values()))
            raise RuntimeError(f"no team chat took it (chat {', '.join(str(c) for c in failed)}): {reasons}"[:600])

    async def poll(self) -> list[InboundEvent]:
        offset = int(self.cursor("offset", 0))
        updates = await self._call("getUpdates", offset=offset, timeout=0, allowed_updates=["message", "callback_query"])
        events: list[InboundEvent] = []
        for u in updates:
            # Saved before the update is handled: one that fails is skipped next time instead of failing every poll.
            offset = max(offset, u["update_id"] + 1)
            self.save_cursor("offset", offset)
            if "callback_query" in u:
                try:
                    await self._on_decision(u["callback_query"])
                except Exception:
                    log.exception("Telegram button %s failed", u["update_id"])
            elif "message" in u and self.setting("customer_intake", False):
                m = u["message"]
                if m.get("chat", {}).get("id") in self.team_chats or not m.get("text"):
                    continue
                sender = m.get("from") or {}
                events.append(InboundEvent(
                    event_type="case.message.received", source=self.name, idempotency_key=f"msg:{m['chat']['id']}:{m['message_id']}",
                    payload={"thread_ref": str(m["chat"]["id"]), "body": m["text"], "external_message_id": str(m["message_id"]),
                             "customer": {"name": " ".join(filter(None, [sender.get("first_name"), sender.get("last_name")])),
                                          "external_id": sender.get("id")}},
                ))
        self.save_cursor("offset", offset)
        return events

    async def _on_decision(self, cq: dict[str, Any]) -> None:
        """Telegram is only the surface. The dispatcher re-verifies identity, level, revision, and expiry."""
        from ..dispatch import DispatchError

        tg_user = (cq.get("from") or {}).get("id")
        # Answered first: Telegram lets a button be answered only for a short while, and an approval that delivers can
        # take longer. A stale or already answered button makes this fail, which must not stop the decision.
        try:
            await self._call("answerCallbackQuery", callback_query_id=cq["id"], text="Working on it…")
        except Exception as e:  # noqa: BLE001
            log.warning("Telegram couldn't answer button %s: %s", cq.get("id"), e)
        reviewer = self.ctx.identity.find_by_chat("telegram", tg_user) if self.ctx.identity else None
        try:
            if str(cq.get("data") or "").startswith("c:"):
                await self._say(cq, await self._close(str(cq["data"])[2:], reviewer))
                return
            verb, draft_id, rev, *rest = cq.get("data", "").split(":")
            shown = rest[0] if len(rest) == 1 else ""  # a button from before the hash was carried rejects, but can't approve
            if reviewer is None:
                raise DispatchError("your Telegram account is not mapped to a reviewer")
            if verb == "a":
                d = await self.ctx.dispatcher.approve(draft_id, reviewer.id, revision=int(rev), content_hash=shown, via="telegram")
                answer = f"Approved r{rev} — {d.status}"
            else:
                await self.ctx.dispatcher.reject(draft_id, reviewer.id, note="Rejected from Telegram", via="telegram")
                answer = "Rejected. Athena will rethink it."
        except (DispatchError, ValueError) as e:
            answer = f"Not done: {e}"
        except Exception:
            log.exception("Telegram decision on %s failed", cq.get("data"))
            answer = "Not done: something went wrong. Open the draft in the console."
        await self._say(cq, answer)

    async def _close(self, case_id: str, who: Any) -> str:
        """A person pressed Close: the same checks as in Slack (chat_bot.close_case)."""
        from .. import closing, permissions
        from ..scope import scope_for

        if who is None:
            return "Not done: your Telegram account is not mapped to a reviewer"
        with self.ctx.db.session() as s:
            row = s.get(Case, case_id)
        if row is None or permissions.lacks(who, "work_cases") or not scope_for(who).allows_case(row):
            return "You can't close that case."
        try:
            return await closing.close_by_person(self.ctx.runtime, case_id, who.id, via="telegram")
        except Exception as e:  # noqa: BLE001 - a helpdesk that refused: it stays open, and they're told why
            log.warning("Telegram: closing %s failed", case_id, exc_info=True)
            return f"Not closed: {type(e).__name__}: {e}"

    async def _say(self, cq: dict[str, Any], answer: str) -> None:
        """The result goes back where the button was pressed, as a reply to the card."""
        message = cq.get("message") or {}
        chat = (message.get("chat") or {}).get("id")
        if chat is None:
            return
        try:
            await self._call("sendMessage", chat_id=chat, text=answer[:4000], reply_to_message_id=message.get("message_id"),
                             link_preview_options={"is_disabled": True})
        except Exception as e:  # noqa: BLE001
            log.warning("Telegram couldn't say how button %s went: %s", cq.get("id"), e)

    async def deliver(self, d: Delivery) -> str:
        if not d.thread_ref:
            raise ValueError("no Telegram chat for this case")
        result = await self._call("sendMessage", chat_id=int(d.thread_ref), text=d.body[:4000])
        return str(result.get("message_id"))
