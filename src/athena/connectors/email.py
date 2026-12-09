"""Plain email: IMAP in, SMTP out, threaded by Message-ID."""

from __future__ import annotations

import asyncio
import email
import email.policy
import hashlib
import imaplib
import logging
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import make_msgid, parseaddr
from typing import Any

from ..events import InboundEvent
from ..followups import AUTOMATION_HEADERS
from .base import Connector, Delivery, register

log = logging.getLogger(__name__)
KEY_LIMIT = 200  # events keep "<source>:<key>" in 300 characters; a longer Message-ID is hashed


def message_key(message_id: str) -> str:
    return message_id if len(message_id) <= KEY_LIMIT else "sha256:" + hashlib.sha256(message_id.encode()).hexdigest()


def tls_context(conn: Connector) -> ssl.SSLContext:
    """Verify the mail server's certificate and name (Python doesn't for IMAP and SMTP unless told to). `ca_file`: the
    CA bundle for a mail server with a private certificate."""
    return ssl.create_default_context(cafile=conn.setting("ca_file") or None)


@register
class Email(Connector):
    type = "email"
    capabilities = frozenset({"intake", "deliver"})

    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self._unseen: dict[str, bytes] = {}  # event key -> IMAP UID, marked Seen only once Athena has stored the event

    async def poll(self) -> list[InboundEvent]:
        return await asyncio.to_thread(self._fetch)

    async def ingested(self, events: list[InboundEvent]) -> None:
        uids = [uid for ev in events if (uid := self._unseen.pop(ev.idempotency_key, None)) is not None]
        if uids:
            await asyncio.to_thread(self._mark_seen, uids)

    def _connect(self) -> imaplib.IMAP4_SSL:
        host = self.setting("imap_host", required=True)
        imap = imaplib.IMAP4_SSL(host, int(self.setting("imap_port", 993)), ssl_context=tls_context(self))
        imap.login(self.setting("username", required=True), self.setting("password", required=True))
        imap.select(self.setting("folder", "INBOX"))
        return imap

    def _mark_seen(self, uids: list[bytes]) -> None:
        imap = self._connect()
        try:
            imap.uid("store", b",".join(uids), "+FLAGS", "(\\Seen)")
        finally:
            _logout(imap)

    def _fetch(self) -> list[InboundEvent]:
        # BODY.PEEK leaves each message unseen: a crash before Athena stores it means it is read again next time, and
        # the event key keeps it from being taken twice. One unreadable message doesn't cost the rest of the batch.
        events = []
        imap = self._connect()
        try:
            _, data = imap.uid("search", None, "UNSEEN")
            for uid in (data[0] or b"").split()[:50]:
                try:
                    _, parts = imap.uid("fetch", uid, "(BODY.PEEK[])")
                    msg = email.message_from_bytes(parts[0][1], policy=email.policy.default)
                    name, addr = parseaddr(msg.get("From", ""))
                    if addr.lower() == str(self.setting("from_address", "")).lower():
                        imap.uid("store", uid, "+FLAGS", "(\\Seen)")  # our own mail: nothing to take in
                        continue
                    message_id = (msg.get("Message-ID") or make_msgid()).strip()
                    refs = (msg.get("References") or msg.get("In-Reply-To") or "").split()
                    body = msg.get_body(preferencelist=("plain", "html"))
                    key = message_key(message_id)
                    events.append(InboundEvent(
                        event_type="case.message.received", source=self.name, idempotency_key=key,
                        payload={"thread_ref": refs[0] if refs else message_id, "subject": msg.get("Subject"),
                                 "body": body.get_content() if body else "", "external_message_id": message_id,
                                 "reply_to": addr, "customer": {"name": name, "email": addr},
                                 # only the headers that say a machine sent it (followups.py): no follow-up for those
                                 "headers": {k: ", ".join(map(str, msg.get_all(k))) for k in AUTOMATION_HEADERS if msg.get_all(k)}},
                    ))
                    self._unseen[key] = uid
                except Exception:
                    log.exception("%s: could not read message %s; it stays unseen", self.name, uid)
        finally:
            _logout(imap)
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


def _logout(imap: Any) -> None:
    try:
        imap.logout()
    except Exception:
        pass
