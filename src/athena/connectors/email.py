"""Plain email: IMAP in, SMTP out, threaded by Message-ID."""

from __future__ import annotations

import asyncio
import email
import email.policy
import imaplib
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import make_msgid, parseaddr

from ..events import InboundEvent
from ..followups import AUTOMATION_HEADERS
from .base import Connector, Delivery, register


def tls_context(conn: Connector) -> ssl.SSLContext:
    """Verify the mail server's certificate and name (Python doesn't for IMAP and SMTP unless told to). `ca_file`: the
    CA bundle for a mail server with a private certificate."""
    return ssl.create_default_context(cafile=conn.setting("ca_file") or None)


@register
class Email(Connector):
    type = "email"
    capabilities = frozenset({"intake", "deliver"})

    async def poll(self) -> list[InboundEvent]:
        return await asyncio.to_thread(self._fetch)

    def _fetch(self) -> list[InboundEvent]:
        host = self.setting("imap_host", required=True)
        imap = imaplib.IMAP4_SSL(host, int(self.setting("imap_port", 993)), ssl_context=tls_context(self))
        events = []
        try:
            imap.login(self.setting("username", required=True), self.setting("password", required=True))
            imap.select(self.setting("folder", "INBOX"))
            _, data = imap.search(None, "UNSEEN")
            for num in (data[0] or b"").split()[:50]:
                _, parts = imap.fetch(num, "(RFC822)")
                msg = email.message_from_bytes(parts[0][1], policy=email.policy.default)
                name, addr = parseaddr(msg.get("From", ""))
                if addr.lower() == str(self.setting("from_address", "")).lower():
                    continue
                message_id = (msg.get("Message-ID") or make_msgid()).strip()
                refs = (msg.get("References") or msg.get("In-Reply-To") or "").split()
                body = msg.get_body(preferencelist=("plain", "html"))
                events.append(InboundEvent(
                    event_type="case.message.received", source=self.name, idempotency_key=message_id,
                    payload={"thread_ref": refs[0] if refs else message_id, "subject": msg.get("Subject"),
                             "body": body.get_content() if body else "", "external_message_id": message_id,
                             "reply_to": addr, "customer": {"name": name, "email": addr},
                             # only the headers that say a machine sent it (followups.py): no follow-up for those
                             "headers": {k: ", ".join(map(str, msg.get_all(k))) for k in AUTOMATION_HEADERS if msg.get_all(k)}},
                ))
        finally:
            try:
                imap.logout()
            except Exception:
                pass
        return events

    async def deliver(self, d: Delivery) -> str:
        return await asyncio.to_thread(self._send, d)

    def _send(self, d: Delivery) -> str:
        if not d.destination or "@" not in d.destination:
            raise ValueError("no customer email address on this case")
        msg = EmailMessage()
        msg["From"] = self.setting("from_address", required=True)
        msg["To"] = d.destination
        msg["Subject"] = d.subject or self.setting("default_subject", "Re: your support request")
        msg_id = make_msgid(domain=str(self.setting("from_address")).split("@")[-1])
        msg["Message-ID"] = msg_id
        if d.thread_ref:
            msg["In-Reply-To"] = d.thread_ref
            msg["References"] = d.thread_ref
        msg.set_content(d.body)
        port, context = int(self.setting("smtp_port", 587)), tls_context(self)
        host = self.setting("smtp_host", required=True)
        with (smtplib.SMTP_SSL(host, port, timeout=30, context=context) if port == 465 else smtplib.SMTP(host, port, timeout=30)) as smtp:
            if port != 465:
                smtp.starttls(context=context)
            smtp.login(self.setting("username", required=True), self.setting("password", required=True))
            smtp.send_message(msg)
        return msg_id
