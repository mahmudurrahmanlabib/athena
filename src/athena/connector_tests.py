"""Test connection (PRD R1): one cheap, read-only call per connector type that proves the settings work.

`Connector.test()` calls run() here, so connector modules stay as they are; a third-party connector can override
test() itself. A test never sends anything to customers or channels unless asked (`send=True`, for webhooks that
can't be checked any other way). Results are kept in kv `connector_test/<name>` for the Health page.
"""

from __future__ import annotations

import asyncio
import imaplib
import smtplib
import time
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Any

from .connector_forms import telegram_minus_hint
from .connectors.email import tls_context
from .db import now

if TYPE_CHECKING:
    from .connectors.base import Connector

TIMEOUT = 15.0


@dataclass
class TestResult:
    ok: bool | None  # None: nothing to check from here (an inbound-only webhook)
    summary: str
    details: dict[str, Any] = field(default_factory=dict)
    checked_at: str = ""
    ms: int = 0

    def row(self) -> dict[str, Any]:
        return asdict(self)


Tester = Callable[["Connector", bool], Awaitable[TestResult]]
TESTERS: dict[str, Tester] = {}


def tester(*types: str) -> Callable[[Tester], Tester]:
    def register(fn: Tester) -> Tester:
        for t in types:
            TESTERS[t] = fn
        return fn
    return register


async def run(conn: Connector, *, send: bool = False) -> TestResult:
    fn = TESTERS.get(conn.type)
    started = time.perf_counter()
    if fn is None:
        result = TestResult(None, f"no connection test for {conn.type} connectors yet")
    else:
        try:
            result = await asyncio.wait_for(fn(conn, send), timeout=TIMEOUT * 2)
        except TimeoutError:
            result = TestResult(False, "timed out")
        except Exception as e:  # the message is for the person setting it up; secrets are redacted by the caller
            result = TestResult(False, _why(e))
    result.checked_at = now().isoformat() + "Z"
    result.ms = round((time.perf_counter() - started) * 1000)
    return result


def _why(e: Exception) -> str:
    status = getattr(getattr(e, "response", None), "status_code", None)
    if status in (401, 403):
        return f"the credentials were refused ({status})"
    if status == 404:
        return "not found (404): check the URL, account or id"
    if status:
        return f"the service answered {status}"
    return f"{type(e).__name__}: {e}" if str(e) else type(e).__name__


async def _get(conn: Connector, url: str, **kwargs: Any) -> Any:
    r = await conn.http.get(url, timeout=TIMEOUT, **kwargs)
    r.raise_for_status()
    return r.json() if r.content else {}


# ----- team channels ------------------------------------------------------------------------


@tester("telegram")
async def _telegram(conn: Any, send: bool) -> TestResult:
    me = await _get(conn, f"{conn.api}/getMe")
    if not me.get("ok"):
        return TestResult(False, f"Telegram refused the bot token: {me.get('description', 'not ok')}")
    bot = me["result"].get("username", "?")
    chats, missing = [], []
    for chat_id in conn.team_chats:
        r = await conn.http.get(f"{conn.api}/getChat", params={"chat_id": chat_id}, timeout=TIMEOUT)
        (chats if r.status_code == 200 and r.json().get("ok") else missing).append(chat_id)
    if missing:
        hint = telegram_minus_hint(missing)
        return TestResult(False, f"@{bot} can't see team chat {', '.join(map(str, missing))}: " + (hint or "add the bot to it"),
                          {"bot": bot})
    if send and chats:
        await conn.notify("Athena connection test: this chat will get approvals and alerts.")
    return TestResult(True, f"signed in as @{bot}" + (f", {len(chats)} team chat(s) reachable" if chats else ", no team_chat_ids yet"),
                      {"bot": bot, "team_chats": chats})


@tester("slack")
async def _slack(conn: Any, send: bool) -> TestResult:
    me = await conn.read("auth.test")
    info = await conn.read("conversations.info", channel=conn.channel)
    channel = info.get("channel", {}).get("name") or conn.channel
    if send:
        await conn.call("chat.postMessage", channel=conn.channel, text="Athena connection test: approvals and alerts come here.")
    return TestResult(True, f"signed in to {me.get('team')} as {me.get('user')}; channel #{channel} found",
                      {"team": me.get("team"), "bot_user": me.get("user_id"), "channel": channel})


@tester("mattermost")
async def _mattermost(conn: Any, send: bool) -> TestResult:
    me = await conn.api("GET", "/users/me")
    channel = await conn.api("GET", f"/channels/{conn.channel}")
    if send:
        await conn.api("POST", "/posts", json={"channel_id": conn.channel, "message": "Athena connection test."})
    return TestResult(True, f"signed in as @{me.get('username')}; channel {channel.get('display_name') or conn.channel} found",
                      {"bot": me.get("username"), "channel": channel.get("name")})


@tester("discord")
async def _discord(conn: Any, send: bool) -> TestResult:
    from .connectors.discord_check import check

    return TestResult(*await check(conn, send))


@tester("chat_webhook")
async def _chat_webhook(conn: Any, send: bool) -> TestResult:
    url = str(conn.setting("url") or "")
    if not url.startswith("https://"):
        return TestResult(False, "the webhook URL must start with https://")
    if not send:
        return TestResult(None, "an incoming webhook can only be checked by posting to it: use Send a test message")
    key = "content" if conn.setting("style", "slack") == "discord" else "text"
    r = await conn.http.post(url, json={key: "Athena connection test."}, timeout=TIMEOUT)
    r.raise_for_status()
    return TestResult(True, "posted a test message")


# ----- customer channels ----------------------------------------------------------------------


@tester("freescout")
async def _freescout(conn: Any, send: bool) -> TestResult:
    data = await _get(conn, f"{conn.base}/api/mailboxes", headers=conn.headers)
    boxes = {int(m["id"]): m.get("name") for m in data.get("_embedded", {}).get("mailboxes", [])}
    want = conn.setting("mailbox_id")
    if want and int(want) not in boxes:
        return TestResult(False, f"mailbox {want} isn't visible to this API key (it sees {', '.join(map(str, boxes)) or 'none'})")
    return TestResult(True, f"API key works; {len(boxes)} mailbox(es)" + (f", using {boxes[int(want)]}" if want else ""),
                      {"mailboxes": boxes})


@tester("chatwoot")
async def _chatwoot(conn: Any, send: bool) -> TestResult:
    data = await _get(conn, f"{conn.base}/inboxes", headers=conn.headers)
    inboxes = {int(i["id"]): i.get("name") for i in data.get("payload", [])}
    want = [int(i) for i in conn.setting("inbox_ids") or []]
    missing = [i for i in want if i not in inboxes]
    if missing:
        return TestResult(False, f"inbox {', '.join(map(str, missing))} isn't in this account", {"inboxes": inboxes})
    return TestResult(True, f"API token works; {len(inboxes)} inbox(es)", {"inboxes": inboxes})


@tester("crisp")
async def _crisp(conn: Any, send: bool) -> TestResult:
    site = await _get(conn, conn.api.base, headers=conn.headers)
    data = site.get("data", site)
    return TestResult(True, f"connected to website {data.get('name') or conn.setting('website_id')}", {"website": data.get("name")})


@tester("github")
async def _github(conn: Any, send: bool) -> TestResult:
    repo = await _get(conn, f"https://api.github.com/repos/{conn.repo}", headers=conn.headers)
    can_write = bool((repo.get("permissions") or {}).get("push") or (repo.get("permissions") or {}).get("triage"))
    if not can_write:
        return TestResult(False, f"the token can read {repo.get('full_name')} but not open issues there", {"repo": repo.get("full_name")})
    return TestResult(True, f"the token can open issues in {repo.get('full_name')}", {"repo": repo.get("full_name")})


@tester("email")
async def _email(conn: Any, send: bool) -> TestResult:
    def check() -> dict[str, Any]:
        out: dict[str, Any] = {}
        context = tls_context(conn)
        imap = imaplib.IMAP4_SSL(conn.setting("imap_host", required=True), int(conn.setting("imap_port", 993)), ssl_context=context,
                                 timeout=TIMEOUT)
        try:
            imap.login(conn.setting("username", required=True), conn.setting("password", required=True))
            status, _ = imap.select(conn.setting("folder", "INBOX"), readonly=True)
            out["imap"] = status
        finally:
            try:
                imap.logout()
            except Exception:
                pass
        port, host = int(conn.setting("smtp_port", 587)), conn.setting("smtp_host", required=True)
        with (smtplib.SMTP_SSL(host, port, timeout=TIMEOUT, context=context) if port == 465
              else smtplib.SMTP(host, port, timeout=TIMEOUT)) as smtp:
            if port != 465:
                smtp.starttls(context=context)
            smtp.login(conn.setting("username", required=True), conn.setting("password", required=True))
            out["smtp"] = "OK"
        return out

    out = await asyncio.to_thread(check)
    if out.get("imap") != "OK":
        return TestResult(False, f"signed in, but the folder {conn.setting('folder', 'INBOX')} couldn't be opened", out)
    return TestResult(True, "IMAP and SMTP sign-in work", out)


# ----- sources Athena reads ---------------------------------------------------------------------


async def _urls(conn: Any, urls: list[str], what: str) -> TestResult:
    if not urls:
        return TestResult(False, f"no {what} configured")
    bad = {}
    for url in urls:
        try:
            r = await conn.http.get(url, timeout=TIMEOUT, follow_redirects=True)
            if r.status_code >= 400:
                bad[url] = r.status_code
        except Exception as e:
            bad[url] = type(e).__name__
    if bad:
        return TestResult(False, f"{len(bad)} of {len(urls)} {what} failed", {"failed": bad})
    return TestResult(True, f"all {len(urls)} {what} answered")


@tester("feeds")
async def _feeds(conn: Any, send: bool) -> TestResult:
    feeds = [f for f in conn.setting("feeds", []) or [] if not (isinstance(f, dict) and f.get("enabled") is False)]
    return await _urls(conn, [f["url"] if isinstance(f, dict) else str(f) for f in feeds], "feeds")


@tester("webwatch")
async def _webwatch(conn: Any, send: bool) -> TestResult:
    pages = conn.pages() if hasattr(conn, "pages") else conn.setting("pages", []) or []  # athena.yaml and Watched pages
    if not pages:
        return TestResult(None, "no pages to watch yet: add them under Watched pages, or as pages: in athena.yaml")
    return await _urls(conn, [p["url"] if isinstance(p, dict) else str(p) for p in pages], "watched pages")


@tester("freescout_mcp")
async def _freescout_mcp(conn: Any, send: bool) -> TestResult:
    live = getattr(conn, "_conn", None)
    if live is None:
        await conn.start()
        live = getattr(conn, "_conn", None)
    if live is None:
        return TestResult(False, "couldn't start or reach freescout-mcp")
    tools = getattr(live, "tools", None) or []
    return TestResult(True, f"freescout-mcp is up with {len(tools)} tool(s). {conn.delivery_mode()}")


# ----- inbound webhooks only ----------------------------------------------------------------------


@tester("monitoring", "elevenlabs", "manual")
async def _inbound(conn: Any, send: bool) -> TestResult:
    secret = conn.setting("token") or conn.setting("webhook_secret")
    url = f"{conn.ctx.config.web.public_url.rstrip('/')}/webhooks/{conn.name}"
    if not secret:
        return TestResult(False, f"no token or webhook secret: anyone who finds {url} could post to it", {"webhook_url": url})
    return TestResult(None, f"inbound only: point the service at {url}; Athena checks its secret on every call", {"webhook_url": url})
