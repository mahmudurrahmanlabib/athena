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
import time
from email.message import EmailMessage
from email.utils import make_msgid, parseaddr
from typing import Any

from ..events import InboundEvent
from ..followups import AUTOMATION_HEADERS
from .base import Connector, Delivery, register

log = logging.getLogger(__name__)
MAX_TRIES = 3  # failed reads of one message before it is set aside for a while
RETRY_AFTER = 3600  # seconds a message that keeps failing is set aside before it is tried again
KEY_LIMIT = 200  # events keep "<source>:<key>" in 300 characters; a longer Message-ID is hashed


def message_key(message_id: str) -> str:
    return message_id if len(message_id) <= KEY_LIMIT else hashed_id(message_id.encode())


def hashed_id(data: bytes) -> str:
    """A stand-in Message-ID made from a hash. It keeps the <left@right> form, so a reply's In-Reply-To and References
    that carry it are still valid headers."""
    return f"<sha256.{hashlib.sha256(data).hexdigest()}@athena.invalid>"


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
        self._failed: dict[bytes, tuple[int, float]] = {}  # IMAP UID -> (failed reads, when it last failed)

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
            for uid in [u for u in (data[0] or b"").split() if not self._set_aside(u)][:50]:
                try:
                    _, parts = imap.uid("fetch", uid, "(BODY.PEEK[])")
                    raw = parts[0][1]
                    msg = email.message_from_bytes(raw, policy=email.policy.default)
                    name, addr = parseaddr(msg.get("From", ""))
                    if addr.lower() == str(self.setting("from_address", "")).lower():
                        imap.uid("store", uid, "+FLAGS", "(\\Seen)")  # our own mail: nothing to take in
                        continue
                    # Without a Message-ID the message's own bytes name it, so a second read finds the same event.
                    message_id = (msg.get("Message-ID") or "").strip() or hashed_id(raw)
                    refs = (msg.get("References") or msg.get("In-Reply-To") or "").split()
                    body = msg.get_body(preferencelist=("plain", "html"))
                    key = message_key(message_id)
                    events.append(InboundEvent(
                        event_type="case.message.received", source=self.name, idempotency_key=key,
                        # Thread and message ids go through the same hash as the key: the case and message columns
                        # hold 300 characters, and a reply's References hashes to the same thread.
                        payload={"thread_ref": message_key(refs[0] if refs else message_id), "subject": msg.get("Subject"),
                                 "body": _text(body) if body else "", "external_message_id": key,
                                 "reply_to": addr, "customer": {"name": name, "email": addr},
                                 # only the headers that say a machine sent it (followups.py): no follow-up for those
                                 "headers": {k: ", ".join(map(str, msg.get_all(k))) for k in AUTOMATION_HEADERS if msg.get_all(k)}},
                    ))
                    self._unseen[key] = uid
                except (imaplib.IMAP4.abort, OSError):
                    # The connection dropped: that isn't this message's fault, so stop here and count nothing against
                    # the rest. A refusal about one message (IMAP4.error) comes over a working connection and counts below.
                    log.warning("%s: the mail server stopped answering; the rest waits for the next poll", self.name, exc_info=True)
                    break
                except Exception:
                    # A message we fetched but can't read stays unseen. After a few tries it is set aside for an hour:
                    # otherwise it takes one of the 50 places every poll, and enough of them would stop intake.
                    tries = self._failed.get(uid, (0, 0.0))[0] + 1
                    self._failed[uid] = (tries, time.monotonic())
                    log.exception("%s: could not read message %s (try %d of %d); it stays unseen", self.name, uid, tries, MAX_TRIES)
        finally:
            _logout(imap)
        return events

    def _set_aside(self, uid: bytes) -> bool:
        tries, last = self._failed.get(uid, (0, 0.0))
        return tries >= MAX_TRIES and time.monotonic() - last < RETRY_AFTER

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


def _text(part: Any) -> str:
    """The part's text; a charset Python doesn't know is read as UTF-8 with the unreadable bytes replaced."""
    try:
        return part.get_content()
    except (LookupError, UnicodeError):
        data = part.get_payload(decode=True) or b""
        return data.decode("utf-8", errors="replace") if isinstance(data, bytes) else str(data)


def _logout(imap: Any) -> None:
    try:
        imap.logout()
    except Exception:
        pass
