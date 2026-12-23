"""The Athena dashboard's bridge. `/api/athena/{path}` forwards a short list of Athena's reviewer endpoints to
ATHENA_URL/api/{path}, signed in as ATHENA_REVIEWER with ATHENA_REVIEWER_TOKEN, so the token never reaches the
browser. With AUTH_MODE=athena it signs in as the person instead, with their own Athena session (athena_auth.py), so
Athena shows and allows only what that person may. It sits behind the server's guard like every other route: the session, the JSON rule and the cross-site
check apply before anything is forwarded. Athena-specific, and kept in this file so upstream merges stay easy."""
from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path

import aiohttp
from aiohttp import web

from .config import Settings

log = logging.getLogger("agentwebui")
TIMEOUT = aiohttp.ClientTimeout(total=30)
NO_STORE = {"Cache-Control": "no-store"}  # cases, drafts and customers: never kept in a cache
_ID = r"[A-Za-z0-9_-]+"
# Everything the dashboard reads or does; any other path or method is a 404 and never reaches Athena.
# The home and the Setup tab also read the person's own morning, projects and profile (`me/…`), the setup checklist
# and Health; they save the person's own profile (PUT) and test a connector. The bell in the chat's header reads the
# person's notifications and marks them read. Athena decides who may: an older Athena without a route answers 404 and
# the page leaves that part out.
ALLOWED = {
    "GET": re.compile(rf"inbox|status|usage|metrics|cases|cases/{_ID}|drafts|incidents|incidents/{_ID}|knowledge"
                      r"|me/morning|me/projects|me/profile|setup|health/details"
                      r"|me/notifications"),
    "POST": re.compile(rf"cases/{_ID}/work|drafts/{_ID}/(?:approve|reject|edit)|knowledge|knowledge/{_ID}/status"
                       rf"|connectors/{_ID}/test"
                       r"|me/notifications/seen"),
    "PUT": re.compile(r"me/profile"),
}
# The Athena tab's views read these too (redesign round 3). Added here, one per line, so the list above stays as it is.
ALLOWED["GET"] = re.compile(ALLOWED["GET"].pattern
                            + r"|inbox/stats"  # Inbox: its numbers, 14-day series and open cases
                            + r"|me/now"  # Overview: what needs the person now, the week, quests, recent activity
                            + r"|approvals"  # Approvals: drafts with words, project, waiting time and sources
                            + r"|knowledge/list"  # Knowledge: entries, counts per status and what the person may do
                            + r"|usage/month"  # Usage: this month's model usage and the background budget
                            + r"|me/ai")  # the person's own Claude Code or Codex: connected or not (round 4)
# Voice for chat with the team's ElevenLabs (round 6): what's on, a reading as audio, a dictation's words.
ALLOWED["GET"] = re.compile(ALLOWED["GET"].pattern
                            + r"|voice/config")  # whether read aloud and dictation use ElevenLabs, and today's allowance
ALLOWED["POST"] = re.compile(ALLOWED["POST"].pattern
                             + r"|voice/speak"  # {text} → audio/mpeg, passed on as it arrives (see _stream)
                             + r"|voice/transcribe")  # {audio (base64), mime, seconds, language} → {text}
# Knowledge per product (round 8): an Admin puts an older entry with no product into one.
ALLOWED["POST"] = re.compile(ALLOWED["POST"].pattern
                             + rf"|knowledge/{_ID}/product")  # {product_id} → the entry now belongs to that product
# SLA (round 10, owner_sla.py): "Waiting on us" on the person's inboxes, and Take it / I'm on it / Not me.
ALLOWED["GET"] = re.compile(ALLOWED["GET"].pattern + r"|sla/queue")
ALLOWED["POST"] = re.compile(ALLOWED["POST"].pattern + rf"|cases/{_ID}/sla/(?:take|claim|pass)")
# Owners for unowned tickets (Athena's assign.py): a case's suggested owner is assigned from its page ({user}).
ALLOWED["POST"] = re.compile(ALLOWED["POST"].pattern + rf"|cases/{_ID}/assign")
# Private chats (round 10): who a person can share a chat with, names only (any signed-in person may ask).
ALLOWED["GET"] = re.compile(ALLOWED["GET"].pattern + r"|people/directory")
# Waiting approvals (Athena's recheck.py): Check again on a row, a selection or a filter, and Dismiss with one reason.
ALLOWED["POST"] = re.compile(ALLOWED["POST"].pattern + r"|approvals/(?:check|dismiss)")
# Search (Athena's search.py): {q, type, offset} → results by type, only what this person may open there. POST, so the
# words are in no address.
ALLOWED["POST"] = re.compile(ALLOWED["POST"].pattern + r"|search")
STREAMED = re.compile(r"voice/speak")  # answers that may be audio: streamed, not read whole
# A reading streams for as long as it takes to say; only a stall (no bytes for this long) ends it.
STREAM_TIMEOUT = aiohttp.ClientTimeout(total=None, sock_connect=10, sock_read=45)


@dataclass
class Bridge:
    url: str
    reviewer: str
    authorization: str  # the Basic header, made here: aiohttp's BasicAuth is deprecated and its successor is new
    http: aiohttp.ClientSession | None = None
    per_person: bool = False  # AUTH_MODE=athena: each request carries the signed-in person's own session
    config_version: str = ""  # Athena's X-Athena-Config, last seen
    agents: tuple[str, ...] = field(default_factory=tuple)  # the agents that are Athena (`athena acp`)


BRIDGE = web.AppKey("athena", Bridge)
CONFIG_HEADER = "X-Athena-Config"  # changes whenever athena.yaml, the console's override or their .env changes
CONFIG_POLL_SECONDS = 60  # also asked of /healthz this often, so agents catch up when nobody opens the dashboard


def athena_agents(settings: Settings) -> tuple[str, ...]:
    """The configured agents that run Athena itself (`athena acp`), whose settings follow Athena's config files."""
    return tuple(a.id for a in settings.agents  # an agent per person (`athena ai-exec … claude-agent-acp`) isn't Athena
                 if not a.per_person
                 and (a.id == "athena" or any(Path(part).name.startswith("athena") for part in a.command[:2])))


def setup(app: web.Application, settings: Settings) -> None:
    """Add the route. With ATHENA_URL set, the bridge also gets its own HTTP client for the app's lifetime."""
    enabled = bool(settings.athena_url)
    pair = f"{settings.athena_reviewer}:{settings.athena_reviewer_token}".encode()
    app[BRIDGE] = Bridge(settings.athena_url, settings.athena_reviewer, f"Basic {base64.b64encode(pair).decode()}",
                         per_person=settings.auth_mode == "athena", agents=athena_agents(settings))
    app.add_routes([web.get("/api/athena/{path:.+}", forward, allow_head=False),
                    web.post("/api/athena/{path:.+}", forward),
                    web.put("/api/athena/{path:.+}", forward)])
    if enabled:
        app.cleanup_ctx.append(_client)


async def prompt_meta(request: web.Request, chat: dict) -> dict | None:
    """For a message to Athena herself (`athena acp`), as ACP `_meta`: with AUTH_MODE=athena, who sent it, so Athena
    acts with that person's access, runs on their own Claude Code or Codex and asks them, not her operator, to confirm
    a change (Athena already said who the session belongs to: athena_auth.session_of, cached); and the Athena product
    the chat's project stands for (config.athena_product), so she uses that product's knowledge only. None for any
    other agent. With per-person sign-in and nobody named, nothing is sent: Athena would act for her operator."""
    bridge = request.app[BRIDGE]
    target = str(chat.get("target") or "")
    if chat.get("kind") != "agent" or target not in bridge.agents:
        return None
    person = await person_meta(request, target)
    if bridge.per_person and person is None:  # signed in per person, but Athena named nobody: never send it unnamed
        raise web.HTTPUnauthorized(text='{"error": "sign in first"}', content_type="application/json")
    meta: dict[str, str] = dict((person or {}).get("athena") or {})
    product = _chat_product(request, chat)
    if product:
        meta["product"] = product
    return {"athena": meta} if meta else None


PERSON_MENU_SECONDS = 60  # a person's saved Athena menu is asked again after this: it says which of their AI is connected


def shared_menu(app: web.Application, agent_id: str) -> bool:
    """Whether one saved menu (models, effort) serves everyone for this agent. Not Athena's with per-person sign-in:
    her menu is each person's own Claude Code and Codex (round 8), so one person's menu is never shown to another,
    and a menu saved before that change (the team's OpenRouter models) is never shown at all."""
    bridge = app.get(BRIDGE)
    if bridge is not None and bridge.per_person and _runs_per_person(app, agent_id):
        return False  # each person runs their own (Agent.per_person): their menu is theirs
    return bridge is None or not bridge.per_person or agent_id not in bridge.agents


def _runs_per_person(app: web.Application, agent_id: str) -> bool:
    from .server import SETTINGS

    agent = app[SETTINGS].agent(agent_id)
    return agent is not None and agent.per_person


async def options_key(request: web.Request, agent_id: str) -> str | None:
    """Where an agent's menu is saved: the agent, or for Athena with per-person sign-in the agent and the person
    ("athena@sam"). None: Athena's menu with nobody signed in, which isn't saved."""
    if shared_menu(request.app, agent_id):
        return agent_id
    if _runs_per_person(request.app, agent_id):
        person = await person_id(request)
    else:
        meta = await person_meta(request, agent_id)
        person = ((meta or {}).get("athena") or {}).get("person")
    return f"{agent_id}@{person}" if person else None


async def person_meta(request: web.Request, agent_id: str) -> dict | None:
    """Who is chatting, for any request to an Athena agent: also sent when a session opens (session/new), so Athena
    knows the chat is that person's and offers only their own Claude Code or Codex in its model menu."""
    bridge = request.app[BRIDGE]
    if not bridge.per_person or agent_id not in bridge.agents:
        return None
    from .athena_auth import session_of, token_of

    session = await session_of(request, token_of(request))
    person = ((session or {}).get("user") or {}).get("id")
    return {"athena": {"person": str(person)}} if person else None


async def person_id(request: web.Request) -> str | None:
    """The signed-in person's Athena account id with AUTH_MODE=athena, whose chats are their own (server._chat_for).
    None without per-person sign-in: one shared PASSWORD (or none) is one person, who has every chat."""
    bridge = request.app.get(BRIDGE)
    if bridge is None or not bridge.per_person:
        return None
    from .athena_auth import session_of, token_of

    person = (((await session_of(request, token_of(request))) or {}).get("user") or {}).get("id")
    if not person:  # the guard let a session through, so Athena named nobody: never fall back to "everyone"
        raise web.HTTPUnauthorized(text='{"error": "sign in first"}', content_type="application/json")
    return str(person)


async def person_email(request: web.Request) -> str:
    """The signed-in person's email with AUTH_MODE=athena (for AGENT_<ID>_PEOPLE), else ""."""
    bridge = request.app.get(BRIDGE)
    if bridge is None or not bridge.per_person:
        return ""
    from .athena_auth import session_of, token_of

    return str((((await session_of(request, token_of(request))) or {}).get("user") or {}).get("email") or "")


async def directory_ids(request: web.Request) -> set[str] | None:
    """The ids of the people a chat can be shared with (Athena's `people/directory`, asked as this person), or None
    when Athena doesn't answer."""
    bridge = request.app[BRIDGE]
    if bridge.http is None:
        return None
    from .athena_auth import token_of

    try:
        async with bridge.http.get(f"{bridge.url}/api/people/directory", timeout=TIMEOUT, allow_redirects=False,
                                   headers={"Authorization": f"Bearer {token_of(request)}"}) as answer:
            if answer.status != 200:
                return None
            data = await answer.json(content_type=None)
    except (aiohttp.ClientError, TimeoutError, ValueError):
        return None
    people = data.get("people") if isinstance(data, dict) else None
    return {str(p["id"]) for p in people if isinstance(p, dict) and p.get("id")} if isinstance(people, list) else None


def _chat_product(request: web.Request, chat: dict) -> str | None:
    """The Athena product (products.id) linked to the chat's project, if any."""
    if not chat.get("project_id"):
        return None
    from .server import STORE

    project = request.app[STORE].get_project(chat["project_id"])
    product = ((project or {}).get("config") or {}).get("athena_product")
    return str(product) if isinstance(product, str) and product.strip() else None


def client_config(settings: Settings) -> dict[str, bool]:
    """What the page needs to know: whether to show the dashboard."""
    return {"enabled": bool(settings.athena_url)}


async def _client(app: web.Application):
    async with aiohttp.ClientSession() as http:
        app[BRIDGE].http = http
        watcher = asyncio.create_task(_watch_config(app)) if app[BRIDGE].agents else None
        yield
        if watcher:
            watcher.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await watcher
        app[BRIDGE].http = None


async def note_config(app: web.Application, version: str | None) -> None:
    """Athena answered with its config version. When it changed, its `athena acp` agents restart once they're idle,
    so they read the new settings (the first version seen is only remembered)."""
    bridge = app[BRIDGE]
    if not version or version == bridge.config_version:
        return
    changed, bridge.config_version = bool(bridge.config_version), version
    if changed and bridge.agents:
        from .server import AGENTS

        stopped = await app[AGENTS].restart_when_idle(list(bridge.agents))
        log.info("Athena's settings changed: restarted %s; the rest restart after their reply",
                 ", ".join(stopped) or "no agent yet")


async def _watch_config(app: web.Application) -> None:
    bridge = app[BRIDGE]
    while True:
        if bridge.http is not None:
            try:
                async with bridge.http.get(f"{bridge.url}/healthz", timeout=TIMEOUT, allow_redirects=False) as answer:
                    await note_config(app, answer.headers.get(CONFIG_HEADER))
            except (aiohttp.ClientError, TimeoutError):
                pass  # Athena restarting or down: ask again later
        await asyncio.sleep(CONFIG_POLL_SECONDS)


def _error(status: int, message: str) -> web.Response:
    return web.json_response({"error": message}, status=status, headers=NO_STORE)


async def forward(request: web.Request) -> web.StreamResponse:
    """Athena's status and JSON as they are. Two exceptions: Athena refusing our reviewer becomes a 502, because a
    401 here means the browser's own session ended; and an answer that isn't JSON becomes a 502. In athena mode the
    session *is* the browser's, so Athena's 401 passes through and signs the page out. A reading aloud (STREAMED
    paths answered with audio) is passed on chunk by chunk as it arrives, so playback starts before it ends."""
    bridge = request.app[BRIDGE]
    path = request.match_info["path"]
    if bridge.http is None:
        return _error(404, "the Athena dashboard is off: set ATHENA_URL in .env")
    if not ALLOWED[request.method].fullmatch(path):
        return _error(404, "no such Athena route")
    body = None
    if request.method in ("POST", "PUT"):
        try:
            body = await request.json() if request.can_read_body else {}
        except ValueError:
            return _error(400, "invalid JSON")
        if not isinstance(body, dict):
            return _error(400, "expected an object")
    authorization = bridge.authorization
    if bridge.per_person:
        from .athena_auth import token_of

        authorization = f"Bearer {token_of(request)}"
    streamed = bool(STREAMED.fullmatch(path))
    try:
        async with bridge.http.request(request.method, f"{bridge.url}/api/{path}", params=request.query, json=body,
                                       headers={"Authorization": authorization},
                                       timeout=STREAM_TIMEOUT if streamed else TIMEOUT,
                                       allow_redirects=False) as upstream:
            version = upstream.headers.get(CONFIG_HEADER)
            if streamed and upstream.status == 200 and upstream.content_type.startswith("audio/"):
                await note_config(request.app, version)
                return await _stream(request, upstream)
            status, kind, data = upstream.status, upstream.content_type, await upstream.read()
        await note_config(request.app, version)
    except (aiohttp.ClientError, TimeoutError) as exc:
        log.warning("Athena at %s is unreachable: %s", bridge.url, type(exc).__name__)
        return _error(502, "Athena is unreachable")
    if status == 401 and bridge.per_person:
        from .athena_auth import forget, token_of

        forget(request.app, token_of(request))
        return _error(401, "your Athena session ended; sign in again")
    if status == 401:
        log.warning("Athena refused reviewer %r: check ATHENA_REVIEWER and ATHENA_REVIEWER_TOKEN", bridge.reviewer)
        return _error(502, "Athena refused this server's reviewer: check ATHENA_REVIEWER and ATHENA_REVIEWER_TOKEN")
    if not data:
        return web.Response(status=status, headers=NO_STORE)
    if kind != "application/json":
        return _error(502, f"Athena answered {status} without JSON")
    if path == "me/projects" and request.method == "GET" and status == 200:
        from . import product_folders

        try:  # each product on the person's list gets its folder (product_folders.py)
            product_folders.remember(request.app, authorization, json.loads(data))
        except (ValueError, OSError) as exc:
            log.warning("couldn't make the product folders: %s", exc)
    return web.Response(body=data, status=status, content_type="application/json", headers=NO_STORE)


async def _stream(request: web.Request, upstream: aiohttp.ClientResponse) -> web.StreamResponse:
    """Audio from Athena to the browser as it comes. Once the first bytes are sent the status can't change, so a
    break in the middle just ends the audio; the browser plays what it got."""
    response = web.StreamResponse(status=200, headers={**NO_STORE, "Content-Type": upstream.content_type,
                                                       "X-Accel-Buffering": "no"})
    await response.prepare(request)
    try:
        async for chunk in upstream.content.iter_chunked(16 * 1024):
            await response.write(chunk)
        await response.write_eof()
    except (aiohttp.ClientError, TimeoutError) as exc:
        log.warning("Athena's audio broke off: %s", type(exc).__name__)
    except ConnectionResetError:
        pass  # the person stopped listening
    return response
