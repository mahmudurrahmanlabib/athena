"""Telegram: team alerts, one-tap approvals (verified server-side), and optional customer chat."""

from __future__ import annotations

import ipaddress
import logging
import re
from typing import Any
from urllib.parse import urlsplit

from .. import evidence
from ..db import Case
from ..events import InboundEvent
from .base import Connector, Delivery, register
from .routing import Routes
from .telegram_cards import PREFIX, CardSurface, TelegramError

log = logging.getLogger("athena.telegram")


MAX_TEXT = 4000  # Telegram's limit is 4096, counted as units() does
MAX_REPLY = 2500
_DOMAIN = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z][a-z0-9-]*[a-z0-9]")
_LOCAL = (".local", ".localhost", ".localdomain", ".internal", ".lan", ".home.arpa", ".test", ".invalid")


def web_address(url: str) -> bool:
    """A link Telegram takes on a button: http(s) on a public host. It refuses the whole message, and so the approval,
    for a local one (http://localhost:8080) or a broken one."""
    try:
        parts = urlsplit(url or "")
        host = (parts.hostname or "").removesuffix(".")
        port = parts.port
    except ValueError:
        return False
    if parts.scheme not in ("http", "https") or "@" in parts.netloc or port == 0 or not url.isprintable() or " " in url:
        return False
    try:
        ip = ipaddress.ip_address(host)
        return ip.is_global and not ip.is_multicast
    except ValueError:
        pass
    try:
        host = host.encode("idna").decode()
    except ValueError:
        return False
    return _DOMAIN.fullmatch(host) is not None and not host.endswith(_LOCAL)


def units(text: str) -> int:
    """Length as Telegram counts it: UTF-16 units, so most emoji are two."""
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


def cut(text: str, limit: int) -> str:
    """At most `limit` units, with "…" where text was left out."""
    if units(text) <= limit:
        return text
    return text.encode("utf-16-le", "surrogatepass")[:max(limit - 1, 0) * 2].decode("utf-16-le", "ignore").rstrip() + "…"


def card_text(text: str, draft: dict[str, Any], outcome: str = "") -> str:
    """An approval card in one message. The headline, confidence, links and reply have their room first, less a line each for
    the evidence and the reviewer note, which share what is left: neither can push the reply or the links off the card.
    `outcome` ends a closed card (telegram_cards.py)."""
    from .. import verification
    from .chat_bot import private

    title = cut(private(str(draft.get("case_title") or draft.get("case_id") or "-")), 300)
    sure = evidence.confidence_line(draft)
    top = f"{cut(text, 600)}\n\nCase: {title}" + (f"\n{sure}" if sure else "")
    links = str(draft.get("console_url") or "")
    if (link := draft.get("case_link")) and str(link.get("url") or "").startswith("http"):  # round 10
        more = f"\n{link.get('title') or 'Open'} {link.get('label') or ''}: {link['url']}"
        links += more if units(more) <= 400 else ""  # cut, it would lead somewhere else
    links += f"\n\n{cut(private(outcome), 600)}" if outcome else ""
    checked = verification.card_line(draft.get("verification"))  # the claim check (features.draft_verification)
    about = [private(checked)] if checked else []
    about += [f"Written by: {draft['model']}"] if draft.get("model") else []  # features.model_routing
    about += [str(draft["judgments"])] if draft.get("judgments") else []  # features.jev_supervisor
    extra = cut("".join(f"\n{x}" for x in about), 500)
    # features.card_actions (cards.lines): room of their own, so the lines above can't push them off
    extra += cut("".join(f"\n{private(str(x))}" for x in draft.get("card_lines") or []), 700)
    found = evidence.count(draft.get("evidence"))
    room = MAX_TEXT - units(f"{top}\nReviewer note: {extra}\n\n---\n\n---\n{links}") - (170 if found else 60)
    body = cut(private(str(draft.get("body") or "")), max(min(MAX_REPLY, room), 0))
    note = private(str(draft.get("internal_summary") or "-"))
    frame = f"{top}\nReviewer note: {extra}\n\n---\n{body}\n---\n{links}"
    left = MAX_TEXT - units(frame)
    shown = evidence.lines(draft.get("evidence"), hide=private, limit=max(min(900, left - min(units(note), left // 2) - 30), 0), size=units)
    listed = f"Evidence ({found}):\n" + "\n".join(shown) + "\n\n" if shown else ""
    note = cut(note, max(left - units(listed), 1))
    return f"{top}\nReviewer note: {note}{extra}\n\n---\n{body}\n---\n{listed}{links}"


@register
class Telegram(CardSurface, Connector):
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
            raise TelegramError(f"Telegram {method}{f' to chat {chat}' if chat is not None else ''}: {reason}", r.status_code)
        return data.get("result")

    async def notify(self, text: str, *, draft: dict[str, Any] | None = None, case: dict[str, Any] | None = None,
                     kind: str | None = None) -> None:
        """Every team chat (or the routed one) hears it. A chat that refuses it doesn't stop the others; only when every
        chat refused it does this raise, so the dispatcher keeps the notice and tries again later."""
        from .chat_bot import CLOSE_KINDS, private

        # Like Slack and Mattermost: the team chat sees the case, not the customer's email address or phone number.
        if draft is None and case and case.get("judgments"):  # features.jev_supervisor
            text += f"\n{case['judgments']}"
        text = private(text)
        markup = shows = None
        if draft:
            draft, shows = self.dress(draft)  # features.card_actions
            text = card_text(text, draft)
            markup = {"inline_keyboard": self.approval_keyboard(draft)}
        elif case and (link := case.get("link")) and str(link.get("url") or "").startswith("http"):  # round 10
            text += f"\n{link.get('title') or 'Open'} {link.get('label') or ''}: {link['url']}"
        if markup is None and case and case.get("id") and kind in CLOSE_KINDS:
            markup = {"inline_keyboard": [[{"text": "Close", "callback_data": f"c:{case['id']}"}]]}
        picked = self.routes.pick(case, kind)
        chats = [int(picked)] if picked else self.team_chats
        failed: dict[int, str] = {}
        for chat in chats:
            try:
                sent = await self._call("sendMessage", chat_id=chat, text=cut(text, MAX_TEXT), reply_markup=markup,
                                        link_preview_options={"is_disabled": True})
                self.posted(draft, chat, sent, shows)
            except Exception as e:  # noqa: BLE001  (one bad chat id must not keep the notice from the other chats)
                failed[chat] = str(e)
                log.warning("Telegram notice to chat %s failed: %s", chat, e)
        if chats and len(failed) == len(chats):
            reasons = "; ".join(dict.fromkeys(failed.values()))
            raise RuntimeError(f"no team chat took it (chat {', '.join(str(c) for c in failed)}): {reasons}"[:600])

    def approval_keyboard(self, draft: dict[str, Any]) -> list[list[dict[str, str]]]:
        """The buttons under a draft's card."""
        from .chat_bot import approval_key

        key = approval_key(draft)  # a:drf_…:rev:hash16 stays inside Telegram's 64 bytes
        rows = [[{"text": f"✅ {draft.get('approve_label') or 'Approve'}", "callback_data": f"a:{key}"},
                 {"text": "✖️ Reject", "callback_data": f"r:{key}"}]]
        if web_address(str(draft.get("console_url") or "")):  # as on Slack's card: editing happens in the console
            rows.append([{"text": "✏️ Edit in console", "url": draft["console_url"]}])
        return self.card_keyboard(draft, rows)  # features.card_actions

    async def send_page(self, chat_id: str, text: str, page_id: str) -> None:
        """One page to a person's own chat, with the button that stops it (connectors/pager.py)."""
        await self._call("sendMessage", chat_id=int(chat_id), text=cut(text, MAX_TEXT), link_preview_options={"is_disabled": True},
                         reply_markup={"inline_keyboard": [[{"text": "I've got it", "callback_data": f"p:{page_id}"}]]})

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
            elif "message" in u and await self.note_given(u["message"]):  # a reviewer's note, never a customer's message
                continue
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

        if str(cq.get("data") or "").startswith(PREFIX):  # the new card's buttons (features.card_actions)
            await self.card_pressed(cq)
            return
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
            if str(cq.get("data") or "").startswith("p:"):
                await self._say(cq, await self._ack_page(str(cq["data"])[2:], reviewer, tg_user))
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
        await self.card_decided(cq, reviewer)  # features.card_actions

    async def _ack_page(self, page_id: str, who: Any, tg_user: Any) -> str:
        """Someone pressed "I've got it" on a page: it stops for everyone, when Athena knows who they are."""
        if who is None:
            self.ctx.db.audit(self.ctx.config.organization_id, f"telegram:{tg_user}", "page.ack_denied", None, page_id=page_id[:60],
                              reason="not mapped")
            return "Not done: your Telegram account is not mapped to a reviewer, so the page goes on"
        return await self.ctx.runtime.pager.ack(page_id, who.id, via="telegram")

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
