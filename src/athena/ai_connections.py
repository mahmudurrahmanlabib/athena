"""Each person connects their own AI (Claude Code with their Claude plan, Codex with their ChatGPT plan).

An Admin decides which of these people may connect (Settings → Background → Team AI). The team's own AI (OpenRouter, a local model,
the Anthropic API, or none: supervisor only) is separate. A person's AI only ever runs with that person's own sign-in
(run_env), only for what is theirs: their own chats, a draft they start, and, when an Admin picks the Background mode
"Each owner's own AI", drafts for the waiting tickets they own, only while they allow it, and never more than their
daily cap (background_ok). With the claim checker set to "each owner's own AI" (verification.py), it also checks the
claims in drafts on cases they own, under the same rules and its own count (CHECK_RUNS_NS). Every other kind of
background work never uses it.

Round 8: a person's chats in the chat app (ACP naming the signed-in person: CHAT_ORIGINS) run only on their own
Claude Code or Codex, never on the team's AI. A chat set to a team model before ("sonnet") runs on their own AI
instead. Elsewhere (Slack and Mattermost, the console's /api/chat, the terminal) their own AI is used when they
connected one, else the team's.

What is stored where (one row per person and AI in `ai_connections`, migrations/0801):
- Claude Code: the long-lived token the person made with `claude setup-token` on their own computer (Claude Pro or
  Max), encrypted with the server key (secretbox, like connector secrets). A run for that person gets it as
  CLAUDE_CODE_OAUTH_TOKEN, with CLAUDE_CONFIG_DIR set to their own empty folder (<data_dir>/ai/<user>/claude, mode 700),
  and every other Claude or Anthropic sign-in variable of the server removed, so the server's own login is never used.
- Codex: the CLI's own sign-in, in that person's CODEX_HOME (<data_dir>/ai/<user>/codex, mode 700; Codex keeps
  auth.json there, mode 600, and refreshes it). "Sign in with ChatGPT" runs `codex login --device-auth` there and shows
  the person the link and the one-time code; "Use an OpenAI API key" pipes the key to `codex login --with-api-key`,
  and the key is also kept encrypted in the row so a lost auth.json can be made again.
- Antigravity (plan 043, off until an Admin turns it on): agy's own Google sign-in, in that person's GEMINI_HOME
  (<data_dir>/ai/<user>/antigravity, mode 700; agy keeps antigravity-acp/acp_token.json there, mode 600, and
  refreshes it). "Sign in with Google" runs `agy acp --login` there: the person opens the Google link it prints, and
  pastes back the code Antigravity's page shows them. Athena stores no secret of its own and never reads that file.
- Which one the person's chats use (`preferred`): claude-code, codex or antigravity, in the key-value store. An older "team" row
  reads as unset: their chats use the one they connected (Claude Code first).

Tokens are never shown back, not even in part. Turning a provider off (`set_allowed`) stops every connection to it
from being used at once; the rows stay until their person disconnects.

Hiding is only about lists. An Admin hides one for everyone (`set_team_choices`), a person for themself (`set_hidden`):
it leaves the cards, the menus and the "not set up" counts (`listed`). It never touches a connection: one that is
connected still works, and stays the AI its person's chats use until they pick another.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
import shutil
import tempfile
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sqlalchemy import DateTime, String, Text, select
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base, now
from .providers.base import BrainUnavailable
from .timefmt import ago as _ago

if TYPE_CHECKING:
    from .config import Config
    from .db import Database
    from .runtime import Athena

log = logging.getLogger("athena.ai_connections")

# Connected by each person, with their own account. In the order the Connect AI step shows them.
PERSONAL: tuple[str, ...] = ("claude-code", "codex", "antigravity")
PERSONAL_LABELS = {"claude-code": "Claude Code", "codex": "Codex", "antigravity": "Antigravity"}
PLANS = {"claude-code": "Your own Claude Pro or Max plan", "codex": "Your own ChatGPT plan or OpenAI API key",
         "antigravity": "Your own Google account"}
# Off until an Admin turns it on (Settings → Background → Team AI): a newer CLI, whose terms the Admin checks first.
OFF_BY_DEFAULT = ("antigravity",)
_NS, _KEY = "ai", "allowed"
_PREF_NS = "ai.preferred"
_TEAM_HIDDEN = "hidden"  # in _NS: what an Admin hid for everyone
_HIDDEN_NS = "ai.hidden"  # per person: what they hid for themself

PREFIX = "personal:"  # a person's own AI in the chat's model menu: personal:claude-code, personal:codex, personal:antigravity
TEAM = "team"  # "Use for my chats: Team AI" before round 8; a stored "team" now reads as unset
CHOICES = PERSONAL  # what "Use for my chats" can be: chats run only on the person's own AI
CHAT_ORIGINS = ("acp",)  # the chat app (ACP, naming the signed-in person): a person's chats run on their own AI only
PAGE = "/account/ai"  # the console page; inside the chat app it's CHAT_LINK
CHAT_LINK = "#/athena/settings?p=/account/ai"
CLAUDE_TOKEN_PREFIX = "sk-ant-oat"
BINARIES = {"claude-code": "claude", "codex": "codex", "antigravity": "agy"}
BINARY_ENV = {"claude-code": "ATHENA_CLAUDE_CLI", "codex": "ATHENA_CODEX_CLI",  # where the CLI is, when not on PATH
              "antigravity": "ATHENA_ANTIGRAVITY_CLI"}
FOLDERS = {"claude-code": "claude", "codex": "codex", "antigravity": "antigravity"}  # <data_dir>/ai/<user>/<folder>
# The server's own sign-ins: removed from a person's run, so it can only ever use what that person connected.
SCRUB: dict[str, tuple[str, ...]] = {
    "claude-code": ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_BASE_URL",
                    "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CONFIG_DIR", "ANTHROPIC_API_KEY_HELPER"),
    "codex": ("OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL", "CODEX_HOME"),
    # As T3 Code removes them: any Google key or project of the server's would stand in for the person's own sign-in.
    "antigravity": ("GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_APPLICATION_CREDENTIALS", "GOOGLE_CLOUD_PROJECT",
                    "GOOGLE_CLOUD_LOCATION", "GOOGLE_CLOUD_QUOTA_PROJECT", "GOOGLE_GENAI_USE_VERTEXAI", "GCLOUD_PROJECT",
                    "CLOUDSDK_CORE_PROJECT", "AGY_ACP_CCPA_PROJECT", "AGY_ACP_ENABLE_OAUTH", "GEMINI_HOME",
                    "AGY_ACP_FORCE_FILE_STORAGE", "AGY_CLI_DISABLE_AUTO_UPDATE", "SSH_CONNECTION", "BROWSER"),
}
SCRUB_ALL = tuple(dict.fromkeys(k for keys in SCRUB.values() for k in keys))  # no CLI sees the server's keys for another
# What the team's model needs when it runs on Bedrock or Vertex (Claude Code's documented settings). Only the team's
# run keeps these; a person's run never does, so it can only ever use what that person connected.
TEAM_CLOUD_ENV = ("CLOUD_ML_REGION", "ANTHROPIC_VERTEX_PROJECT_ID", "ANTHROPIC_VERTEX_BASE_URL", "ANTHROPIC_BEDROCK_BASE_URL",
                  "CLAUDE_CODE_SKIP_BEDROCK_AUTH", "CLAUDE_CODE_SKIP_VERTEX_AUTH", "ANTHROPIC_MODEL", "ANTHROPIC_SMALL_FAST_MODEL",
                  "ANTHROPIC_SMALL_FAST_MODEL_AWS_REGION")
TEAM_CLOUD_PREFIXES = ("AWS_", "VERTEX_REGION_", "ANTHROPIC_DEFAULT_")


def team_cloud_env() -> dict[str, str]:
    """The server's Bedrock or Vertex settings, for the team's model only."""
    return {k: v for k, v in os.environ.items() if k in TEAM_CLOUD_ENV or k.startswith(TEAM_CLOUD_PREFIXES)}
TEST_TIMEOUT = 90.0  # seconds for a Test run
LOGIN_START_TIMEOUT = 30.0  # seconds for `codex login --device-auth` to show its link and code
DEVICE_TIMEOUT = 15 * 60.0  # the one-time code expires after 15 minutes
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_URL = re.compile(r"https://\S+")
_CODE = re.compile(r"\b[A-Z0-9]{4,5}-[A-Z0-9]{4,6}\b")
_SAFE_ID = re.compile(r"^[A-Za-z0-9_-][A-Za-z0-9_.-]{0,99}$")


class AIConnection(Base):
    """One person's own AI. Created by migrations/0801_ai_connections.py."""

    __tablename__ = "ai_connections"
    user_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    provider: Mapped[str] = mapped_column(String(32), primary_key=True)  # claude-code | codex | antigravity
    secret: Mapped[str | None] = mapped_column(Text)  # secretbox-encrypted: the Claude token, or an OpenAI API key
    label: Mapped[str] = mapped_column(String(200), default="")  # how they connected, in words (never the secret)
    status: Mapped[str] = mapped_column(String(16), default="connected")  # connected | problem | pending
    detail: Mapped[str] = mapped_column(Text, default="")  # the problem, in words
    checked_at: Mapped[datetime | None] = mapped_column(DateTime)  # the last Test (or sign-in) that worked or failed
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=now, onupdate=now)


class ConnectError(ValueError):
    """Connecting didn't work; the message is one sentence the person can act on."""


class PersonalAIError(BrainUnavailable):
    """A person's chat can't run on the AI it should: the message is one friendly line for that person, with the link
    to Connect your AI. Chat surfaces show it as it is."""


# ----- the Admin's choice ----------------------------------------------------------------------------------------------


def allowed(db: Database) -> list[str]:
    """Which personal AI people may connect. Default: Claude Code and Codex (Antigravity waits for an Admin)."""
    value = db.kv_get(_NS, _KEY)
    if not isinstance(value, list):
        return [p for p in PERSONAL if p not in OFF_BY_DEFAULT]
    return [p for p in PERSONAL if p in value]


def set_allowed(db: Database, providers: Any, *, by: str, org_id: str) -> list[str]:
    chosen = [p for p in PERSONAL if p in set(providers or [])]
    db.kv_set(_NS, _KEY, chosen)
    db.audit(org_id, by, "ai.allowed", providers=chosen)
    return chosen


# ----- hiding: lists only, never a connection ----------------------------------------------------------------------------

TEAM_CHOICES = ("on", "hidden", "off")  # the Admin's choice for each: listed, not listed but still working, turned off


def hidden(db: Database, user_id: str | None = None) -> dict[str, str]:
    """The allowed AI that lists leave out, and who hid each: "team" (an Admin, for everyone) or "you". Without a
    person, only the Admin's. One that is turned off isn't here: turning off is a different thing (`allowed`)."""
    team = db.kv_get(_NS, _TEAM_HIDDEN) or []
    mine = (db.kv_get(_HIDDEN_NS, user_id) or []) if user_id else []
    return {p: "team" if p in team else "you" for p in allowed(db) if p in team or p in mine}


def listed(db: Database, user_id: str | None = None) -> list[str]:
    """The AI to offer this person: allowed, and not hidden. "Not set up" is only ever about these."""
    gone = hidden(db, user_id)
    return [p for p in allowed(db) if p not in gone]


def set_hidden(db: Database, user_id: str, provider: str, hide: bool, *, by: str, org_id: str) -> None:
    """A person hides one of the AI from their own lists, or shows it again. Their connection isn't touched."""
    if provider not in PERSONAL:
        raise ConnectError("Pick Claude Code, Codex or Antigravity.")
    if not hide and hidden(db, user_id).get(provider) == "team":
        raise ConnectError(f"An Admin hid {PERSONAL_LABELS[provider]} for everyone. Ask an Admin to show it again.")
    mine = [p for p in db.kv_get(_HIDDEN_NS, user_id) or [] if p in PERSONAL]
    if (provider in mine) == hide:
        return
    db.kv_set(_HIDDEN_NS, user_id, [p for p in PERSONAL if (p in mine or p == provider) and (hide or p != provider)])
    db.audit(org_id, by, "ai.hidden" if hide else "ai.shown", provider=provider, user_id=user_id)


def team_choices(db: Database) -> dict[str, dict[str, Any]]:
    """For the Admin's settings: each AI's choice (TEAM_CHOICES), and how many people have connected it."""
    ok, gone = allowed(db), hidden(db)
    with db.session() as s:
        rows = list(s.scalars(select(AIConnection.provider).where(AIConnection.status != "pending")))
    return {p: {"choice": "off" if p not in ok else "hidden" if p in gone else "on", "people": rows.count(p)} for p in PERSONAL}


def set_team_choices(db: Database, choices: dict[str, str], *, by: str, org_id: str) -> None:
    """Save an Admin's choice for each AI. One left out of `choices` keeps what it had."""
    now_ = {p: c["choice"] for p, c in team_choices(db).items()}
    if any(c not in TEAM_CHOICES for c in choices.values()):
        raise ValueError("Pick shown, hidden or off for each AI.")
    new = {p: choices.get(p, now_[p]) for p in PERSONAL}
    if [p for p in PERSONAL if new[p] != "off"] != allowed(db):
        set_allowed(db, [p for p in PERSONAL if new[p] != "off"], by=by, org_id=org_id)
    gone = [p for p in PERSONAL if new[p] == "hidden"]
    if gone != list(hidden(db)):
        db.audit(org_id, by, "ai.hidden_for_team", providers=gone)
    db.kv_set(_NS, _TEAM_HIDDEN, gone)


# ----- names -----------------------------------------------------------------------------------------------------------


def is_personal(model_id: str | None) -> bool:
    return bool(model_id) and str(model_id).startswith(PREFIX) and str(model_id)[len(PREFIX):] in PERSONAL


def model_id_for(provider: str) -> str:
    return PREFIX + provider


def provider_of(model_id: str | None) -> str | None:
    return str(model_id)[len(PREFIX):] if is_personal(model_id) else None


def label_for(provider: str) -> str:
    """How the chat's model menu names it: just "Claude Code" or "Codex" (the menu only lists the person's own)."""
    return PERSONAL_LABELS[provider]


def connect_line(provider: str | None = None) -> str:
    """The link a chat answer ends with (a link inside the chat app; the console redirects /account/ai there too)."""
    what = f"your {PERSONAL_LABELS[provider]}" if provider else "your own AI"
    return f"Connect {what} in [Connect your AI]({CHAT_LINK})."


def binary(config: Config, provider: str) -> str | None:
    """The CLI for a person's runs: $ATHENA_CLAUDE_CLI / $ATHENA_CODEX_CLI / $ATHENA_ANTIGRAVITY_CLI, else a configured
    model's cli_path for that provider, else `claude` / `codex` / `agy` on PATH."""
    explicit = os.environ.get(BINARY_ENV[provider], "").strip()
    if explicit:
        return shutil.which(explicit)
    for m in config.model_choices():
        if m.provider == provider and m.cli_path:
            return shutil.which(m.cli_path)
    return shutil.which(BINARIES[provider])


def _folder_name(user_id: str) -> str:
    """A person's folder name: their id when it's a plain one, else a hash of it (never a path)."""
    if _SAFE_ID.match(user_id) and user_id not in (".", ".."):
        return user_id
    return "u-" + hashlib.sha256(user_id.encode()).hexdigest()[:32]


def home(config: Config, user_id: str, provider: str) -> Path:
    """<data_dir>/ai/<user>/claude, …/codex or …/antigravity (not created here)."""
    return Path(config.data_dir).expanduser().resolve() / "ai" / _folder_name(user_id) / FOLDERS[provider]


def private_dir(config: Config, user_id: str, provider: str) -> Path:
    """The person's folder for one AI, created with mode 700 (and its parents under data_dir/ai too)."""
    path = home(config, user_id, provider)
    for p in (path.parent.parent, path.parent, path):
        p.mkdir(mode=0o700, exist_ok=True)
        os.chmod(p, 0o700)
    return path


# What a person's own CLI run (clean_env, apply_env) and agent process (`athena ai-exec`) keep of the server's
# environment: only what a CLI needs to run and reach its service (a proxy, extra CA certificates), never the server's
# keys (ATHENA_SECRET_KEY, connector tokens, model keys) that sit beside them in .env. LC_* variables are kept too.
AGENT_ENV_KEEP = ("PATH", "HOME", "USER", "LOGNAME", "SHELL", "LANG", "LANGUAGE", "TERM", "TZ", "TMPDIR",
                  "HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "NO_PROXY", "https_proxy", "http_proxy", "all_proxy", "no_proxy",
                  "SSL_CERT_FILE", "SSL_CERT_DIR", "NODE_EXTRA_CA_CERTS")


def clean_env(provider: str) -> dict[str, str]:
    """What a CLI run for a person keeps of the server's environment (AGENT_ENV_KEEP and LC_*): never the server's
    own AI sign-ins (for this provider or the other one), its keys, or anything else in its .env."""
    return {k: v for k, v in os.environ.items() if (k in AGENT_ENV_KEEP or k.startswith("LC_")) and k not in SCRUB_ALL}


def apply_env(changes: dict[str, str | None]) -> dict[str, str]:
    """The whole environment of a person's run: clean_env, HOME in their own folder (the one their sign-in lives in),
    then a run_env applied: None removes a variable, a string sets it."""
    env = {**clean_env(""), "NO_COLOR": "1"}
    folder = changes.get("CLAUDE_CONFIG_DIR") or changes.get("CODEX_HOME") or changes.get("GEMINI_HOME")
    if folder:
        env["HOME"] = folder
    for k, v in changes.items():
        if v is None:
            env.pop(k, None)
        else:
            env[k] = v
    return env


# ----- rows ------------------------------------------------------------------------------------------------------------


def get(db: Database, user_id: str, provider: str) -> AIConnection | None:
    with db.session() as s:
        return s.get(AIConnection, (user_id, provider))


def _save(db: Database, user_id: str, provider: str, **fields: Any) -> None:
    with db.session() as s:
        row = s.get(AIConnection, (user_id, provider))
        if row is None:
            row = AIConnection(user_id=user_id, provider=provider)
            s.add(row)
        for k, v in fields.items():
            setattr(row, k, v)
        row.updated_at = now()


def connected(db: Database, user_id: str) -> list[str]:
    """The person's personal AI that are allowed and signed in (not waiting for a sign-in)."""
    ok = set(allowed(db))
    with db.session() as s:
        rows = list(s.scalars(select(AIConnection).where(AIConnection.user_id == user_id)))
    return [p for p in PERSONAL if p in ok and any(r.provider == p and r.status != "pending" for r in rows)]


def summary(db: Database, user_id: str) -> list[dict[str, str]]:
    """For an Admin (People): which personal AI a person connected and whether each works. Never the secret."""
    with db.session() as s:
        rows = {r.provider: r for r in s.scalars(select(AIConnection).where(AIConnection.user_id == user_id))}
    ok = set(allowed(db))
    out = []
    for p in PERSONAL:
        row = rows.get(p)
        if row is None:
            continue
        state = "off" if p not in ok else row.status
        out.append({"provider": p, "name": PERSONAL_LABELS[p], "state": state,
                    "words": {"connected": "Connected", "problem": "Has a problem", "pending": "Signing in",
                              "off": "Turned off by an Admin"}.get(state, state)})
    return out


def status_for(athena: Athena, user_id: str) -> list[dict[str, Any]]:
    """One entry per personal AI the person may connect (Claude Code first), plus any they still have that an Admin
    turned off, so they can remove it. `hidden` says who hid it ("team" or "you"), or None. Words first; the secret
    never."""
    db = athena.db
    ok = allowed(db)
    gone = hidden(db, user_id)
    with db.session() as s:
        rows = {r.provider: r for r in s.scalars(select(AIConnection).where(AIConnection.user_id == user_id))}
    out = []
    for p in PERSONAL:
        row = rows.get(p)
        if p not in ok and row is None:
            continue
        login = _device_state(athena, user_id) if p == "codex" else _google_state(athena, user_id) if p == "antigravity" else None
        if p not in ok:
            state, words = "off", "Turned off by an Admin: your chats don't use it. You can disconnect it."
        elif row is None:
            state, words = "none", "Not connected"
        elif row.status == "pending":
            state, words = "pending", "Waiting for you to sign in"
        elif row.status == "problem":
            state, words = "problem", f"Problem: {row.detail}" if row.detail else "Problem"
        else:
            state = "connected"
            words = "Connected" + (f" · checked {_ago(row.checked_at)}" if row.checked_at else "")
        out.append({"provider": p, "name": PERSONAL_LABELS[p], "allowed": p in ok, "hidden": gone.get(p), "state": state,
                    "words": words,
                    "label": row.label if row else "", "detail": row.detail if row else "",
                    "checked_at": row.checked_at.isoformat() + "Z" if row and row.checked_at else None,
                    "checked": _ago(row.checked_at) if row else "",
                    "connected_at": row.created_at.isoformat() + "Z" if row and row.created_at else None,
                    "via": (("api_key" if row.secret else "chatgpt") if p == "codex" else "google" if p == "antigravity"
                            else None) if row else None,
                    "login": login, "installed": binary(athena.config, p) is not None})
    return out


# ----- which AI a person's chats use ---------------------------------------------------------------------------------------


def stored_preference(db: Database, user_id: str) -> str | None:
    """Claude Code, Codex or Antigravity, as the person chose it; a "team" row from before round 8 reads as None."""
    value = db.kv_get(_PREF_NS, user_id)
    return value if value in CHOICES else None


def preferred(athena: Athena, user_id: str) -> str | None:
    """Which of their own AI the person's chats use: the one they chose while it's allowed and connected, else the
    first they connected (Claude Code, then Codex, then Antigravity), else None (nothing connected)."""
    usable = connected(athena.db, user_id)
    choice = stored_preference(athena.db, user_id)
    if choice in usable:
        return choice
    return usable[0] if usable else None


def own_model(athena: Athena, user_id: str) -> str:
    """The model a person's chat runs on when nothing else is picked: their own AI (preferred), else the first they
    are offered (listed, else allowed), so the chat says how to connect it (run_env)."""
    first = next(iter(listed(athena.db, user_id) or allowed(athena.db)), PERSONAL[0])
    return model_id_for(preferred(athena, user_id) or first)


def _either(providers: list[str]) -> str:
    """"Claude Code or Codex", "Claude Code, Codex or Antigravity"."""
    names = [PERSONAL_LABELS[p] for p in providers]
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} or {names[-1]}"


def set_preferred(athena: Athena, user_id: str, choice: str, *, by: str) -> str:
    if choice not in CHOICES:
        raise ConnectError(f"Pick {_either(allowed(athena.db) or list(PERSONAL))}. Your chats run only on your own AI.")
    if choice not in allowed(athena.db):
        raise ConnectError(f"An Admin turned off {PERSONAL_LABELS[choice]} for this team.")
    if choice not in connected(athena.db, user_id):
        raise ConnectError(f"Connect {PERSONAL_LABELS[choice]} first.")
    athena.db.kv_set(_PREF_NS, user_id, choice)
    athena.db.audit(athena.config.organization_id, by, "ai.preferred", choice=choice, user_id=user_id)
    return choice


def _prefer_if_unset(athena: Athena, user_id: str, provider: str) -> None:
    """Connecting is the intent to use it: the first one a person connects becomes what their chats use."""
    if stored_preference(athena.db, user_id) is None:
        athena.db.kv_set(_PREF_NS, user_id, provider)


def chat_model(athena: Athena, person: str | None, model_id: str | None, *, origin: str = "cli") -> str | None:
    """The model a person's chat runs on. Never raises; for_chat says what's wrong.

    In the chat (`origin` in CHAT_ORIGINS, with a person): only their own AI. The one they picked when it is theirs,
    else own_model; a team model they had picked before ("sonnet") runs on their own AI instead, never on the team's
    key. Anywhere else: the one picked, else their own AI when they connected one, else None (the team's AI)."""
    if person and origin in CHAT_ORIGINS:
        return model_id if is_personal(model_id) else own_model(athena, person)
    if model_id:
        return model_id
    if person:
        choice = preferred(athena, person)
        if choice is not None:
            return model_id_for(choice)
    return None


def for_chat(athena: Athena, person: str | None, model_id: str | None, *,
             origin: str = "cli") -> tuple[str | None, dict[str, str | None] | None]:
    """(model id, run env) for one of a person's chat turns. The env is set only for their own AI.

    Raises PersonalAIError with one friendly line when their pick can't run: not connected, turned off by an Admin, or
    no team AI at all (supervisor only)."""
    mid = chat_model(athena, person, model_id, origin=origin)
    provider = provider_of(mid)
    if provider is not None:
        if not person:
            raise PersonalAIError(f"{label_for(provider)} runs only in a signed-in person's own chat. Pick the team's AI.")
        return mid, run_env(athena, person, provider)
    if person:
        brain = athena.brain
        team = brain.choices.get(mid or brain.default_id)
        if team is not None and team.provider == "none":
            ok = allowed(athena.db)
            if ok:
                names = " or ".join(PERSONAL_LABELS[p] for p in ok)
                raise PersonalAIError(f"There's no team AI on this Athena (supervisor only), so I can't think this one "
                                      f"through. Connect your own {names} in [Connect your AI]({CHAT_LINK}) and I'll "
                                      "use it for your chats. Slash commands (/inbox, /approvals) work without one.")
            raise PersonalAIError("There's no team AI on this Athena (supervisor only), and personal AI is turned off. "
                                  "Ask an Admin to set one up. Slash commands (/inbox, /approvals) work without one.")
    return mid, None


def run_env(athena: Athena, user_id: str, provider: str) -> dict[str, str | None]:
    """The environment for one run on the person's own AI: their sign-in and their own folder. A None value means
    "remove it from the server's environment", so the server's own sign-in can't stand in."""
    if provider not in PERSONAL:
        raise ValueError(f"not a personal AI: {provider}")
    name = PERSONAL_LABELS[provider]
    ok = allowed(athena.db)
    if provider not in ok:
        other = next((PERSONAL_LABELS[p] for p in ok if p != provider), None)
        instead = f"Pick your {other} in the model menu, or ask an Admin. " if other else "Ask an Admin to turn it back on. "
        raise PersonalAIError(f"An Admin turned off {name} for this team, so I can't use yours. {instead}"
                              f"Your AI is in [Connect your AI]({CHAT_LINK}).")
    row = get(athena.db, user_id, provider)
    if row is None or row.status == "pending":
        raise PersonalAIError(f"You haven't connected {name} yet. {connect_line(provider)}")
    env: dict[str, str | None] = dict.fromkeys(SCRUB_ALL)
    if provider == "claude-code":
        try:
            token = athena.secret_box.decrypt(row.secret or "")
        except Exception:
            note_problem(athena, user_id, provider, "Athena can't read your token any more (the server key changed). "
                                                    "Paste a new one.")
            raise PersonalAIError(f"I can't read your {name} token any more. {connect_line(provider)}") from None
        env["CLAUDE_CODE_OAUTH_TOKEN"] = token
        env["CLAUDE_CONFIG_DIR"] = str(private_dir(athena.config, user_id, provider))
    elif provider == "antigravity":
        from .providers import antigravity

        folder = private_dir(athena.config, user_id, provider)
        if not antigravity.signed_in(folder):
            note_problem(athena, user_id, provider, "Antigravity is signed out. Sign in again.")
            raise PersonalAIError(f"Your Antigravity is signed out. {connect_line(provider)}")
        env.update(antigravity.profile_env(folder))
    else:
        folder = private_dir(athena.config, user_id, provider)
        if not (folder / "auth.json").exists():
            note_problem(athena, user_id, provider, "Codex is signed out. Sign in again.")
            raise PersonalAIError(f"Your Codex is signed out. {connect_line(provider)}")
        env["CODEX_HOME"] = str(folder)
    return env


def agent_env(athena: Athena, user_id: str, provider: str) -> dict[str, str]:
    """The whole environment for an agent that runs as one person (the chat app's own Claude Code agent, started by
    `athena ai-exec`): a few plain variables of the server's, then that person's sign-in and folder (run_env).
    Raises PersonalAIError, in words for the person, when they can't use it."""
    env = clean_env(provider)
    env.update({k: v for k, v in run_env(athena, user_id, provider).items() if v is not None})
    return env


def note_problem(athena: Athena, user_id: str, provider: str, words: str) -> None:
    if get(athena.db, user_id, provider) is not None:
        _save(athena.db, user_id, provider, status="problem", detail=words[:500], checked_at=now())


def run_failed(athena: Athena, user_id: str, provider: str, error: str) -> PersonalAIError:
    """A chat run on the person's own AI failed to start or sign in: remember it on their card, and say it in one line."""
    words = explain(provider, error)
    note_problem(athena, user_id, provider, words)
    return PersonalAIError(f"Your {PERSONAL_LABELS[provider]} didn't work: {words} {connect_line(provider)}")


def explain(provider: str, error: str) -> str:
    """The CLI's error, in words a person can act on (its own words kept, shortened)."""
    raw = _ANSI.sub("", str(error or "")).strip()
    low = raw.lower()
    tail = raw[-240:]
    if provider == "claude-code":
        if "401" in low or ("invalid" in low and "token" in low) or "authenticat" in low or "not logged in" in low:
            return f"Claude refused this token; it may have expired or been revoked. Run claude setup-token again and paste the new one. ({tail})"
        if "rate limit" in low or "usage limit" in low or "429" in low:
            return f"Your Claude plan's usage limit is reached for now. ({tail})"
    elif provider == "antigravity":
        if "signed out" in low or "sign in" in low or "-32000" in low or "authenticat" in low or "no browser" in low \
                or "401" in low or "unauthorized" in low:
            return f"Antigravity is signed out or Google refused its sign-in. Sign in with Google again. ({tail})"
        if "rate limit" in low or "quota" in low or "429" in low or "resource exhausted" in low or "resource_exhausted" in low:
            return f"Your Google account's Antigravity limit is reached for now. ({tail})"
    else:
        if "not logged in" in low or "401" in low or "unauthorized" in low or "sign in" in low or "login" in low:
            return f"Codex is signed out or its sign-in was refused. Sign in again. ({tail})"
        if "rate limit" in low or "usage limit" in low or "429" in low or "quota" in low:
            return f"Your plan's usage limit is reached for now. ({tail})"
    if "not found" in low and "install" in low:
        return tail
    return tail or "it stopped without saying why."


# ----- background drafts on the owner's own AI (Background mode owner_ai) ---------------------------------------------

RUNS_NS = "background_runs"  # "<user id>:<their local date>" -> how many background drafts started for them that day
# The same for claim checks on the person's AI (verification.py, checker "owner_ai"): counted apart, against the same
# daily limit, so checks never use up the drafts they check.
CHECK_RUNS_NS = "background_checks"
PAUSED_NS = "background_paused"  # user id -> {"since", "why", "provider", "told": local date they were last told}


def local_day(athena: Athena, user_id: str) -> str:
    """Today in the person's own time zone (the install's when they never chose one), as YYYY-MM-DD."""
    from .profile import get_profile

    zone = get_profile(athena.db, user_id, default_timezone=athena.config.timezone).zone()
    return now().replace(tzinfo=UTC).astimezone(zone).date().isoformat()


def background_runs_today(athena: Athena, user_id: str, *, counter: str = RUNS_NS) -> int:
    return int(athena.db.kv_get(counter, f"{user_id}:{local_day(athena, user_id)}", 0) or 0)


def count_background_run(athena: Athena, user_id: str, *, counter: str = RUNS_NS) -> int:
    """One background draft (or, with CHECK_RUNS_NS, one claim check) started on the person's AI: counted against
    their daily cap. Returns today's count."""
    key = f"{user_id}:{local_day(athena, user_id)}"
    n = int(athena.db.kv_get(counter, key, 0) or 0) + 1
    athena.db.kv_set(counter, key, n)
    return n


def background_paused(athena: Athena, user_id: str) -> dict[str, Any] | None:
    """Why background drafts on the person's AI are paused (a sign-in stopped working), or None."""
    row = athena.db.kv_get(PAUSED_NS, user_id)
    return row if isinstance(row, dict) else None


def pause_background(athena: Athena, user_id: str, provider: str | None, why: str) -> bool:
    """A background run on the person's AI couldn't sign in or start: stop using it until they test or reconnect it.
    Returns whether they should be told now (once per day, in their time zone)."""
    row = background_paused(athena, user_id) or {"since": now().isoformat() + "Z"}
    today = local_day(athena, user_id)
    tell = row.get("told") != today
    athena.db.kv_set(PAUSED_NS, user_id, {**row, "why": why[:500], "provider": provider, "told": today})
    if tell:
        athena.db.audit(athena.config.organization_id, "athena", "ai.background_paused", user_id=user_id, provider=provider,
                        why=why[:300])
    return tell


def resume_background(athena: Athena, user_id: str) -> None:
    """A test or a new sign-in worked on Connect your AI: background drafts on their AI may run again."""
    if background_paused(athena, user_id) is not None:
        athena.db.kv_set(PAUSED_NS, user_id, None)
        athena.db.audit(athena.config.organization_id, user_id, "ai.background_resumed", user_id=user_id)


def background_block(athena: Athena, user_id: str, *, counter: str = RUNS_NS) -> str | None:
    """Why Athena may not draft this person's waiting tickets on their own AI now, or None when it may:
    owner_has_no_ai (nothing connected), owner_switched_off (their own switch), owner_paused (a sign-in stopped
    working), over_cap (today's background drafts reached their daily limit). With `counter=CHECK_RUNS_NS`, the same
    for a claim check of a draft on their case."""
    from .profile import get_profile

    if preferred(athena, user_id) is None:
        return "owner_has_no_ai"
    profile = get_profile(athena.db, user_id, default_timezone=athena.config.timezone)
    if not profile.background_ai:
        return "owner_switched_off"
    if background_paused(athena, user_id) is not None:
        return "owner_paused"
    if background_runs_today(athena, user_id, counter=counter) >= profile.background_daily_cap:
        return "over_cap"
    return None


def background_ok(athena: Athena, user_id: str) -> bool:
    """Whether a background draft may start on this person's own AI now: connected, their switch on, not paused, and
    under their daily cap. The run itself still gets their sign-in only through run_env."""
    return background_block(athena, user_id) is None


# ----- connecting -----------------------------------------------------------------------------------------------------


def _require_allowed(athena: Athena, provider: str) -> None:
    if provider not in allowed(athena.db):
        raise ConnectError(f"An Admin turned off {PERSONAL_LABELS[provider]} for this team.")


def _require_binary(athena: Athena, provider: str) -> str:
    exe = binary(athena.config, provider)
    if exe is None:
        raise ConnectError(f"{PERSONAL_LABELS[provider]} isn't installed on the Athena server. Ask an Admin to install "
                           f"`{BINARIES[provider]}` there (docs/PROVIDERS.md).")
    return exe


async def connect_claude(athena: Athena, user_id: str, token: str, *, by: str | None = None) -> dict[str, Any]:
    """Keep the person's `claude setup-token` token (encrypted) and test it. Returns their Claude Code status."""
    _require_allowed(athena, "claude-code")
    token = "".join(str(token or "").split())  # pasted across lines, or with spaces around it
    if not token.startswith(CLAUDE_TOKEN_PREFIX) or len(token) < 40 or not re.fullmatch(r"[A-Za-z0-9_\-]+", token):
        raise ConnectError("That doesn't look like a Claude Code token. Run claude setup-token on your computer and "
                           f"paste the line that starts with {CLAUDE_TOKEN_PREFIX}.")
    _save(athena.db, user_id, "claude-code", secret=athena.secret_box.encrypt(token), label="Your Claude Pro or Max plan",
          status="connected", detail="", checked_at=None)
    private_dir(athena.config, user_id, "claude-code")
    athena.db.audit(athena.config.organization_id, by or user_id, "ai.connected", provider="claude-code", user_id=user_id)
    result = await test(athena, user_id, "claude-code")
    _prefer_if_unset(athena, user_id, "claude-code")
    return result


async def connect_codex_api_key(athena: Athena, user_id: str, key: str, *, by: str | None = None) -> dict[str, Any]:
    """Sign the person's Codex in with their OpenAI API key (`codex login --with-api-key`), then test it."""
    _require_allowed(athena, "codex")
    key = "".join(str(key or "").split())
    if not key.startswith("sk-") or len(key) < 20 or not re.fullmatch(r"[A-Za-z0-9_\-]+", key):
        raise ConnectError("That doesn't look like an OpenAI API key. It starts with sk- (platform.openai.com → API keys).")
    exe = _require_binary(athena, "codex")
    cancel_device_login(athena, user_id)
    folder = private_dir(athena.config, user_id, "codex")
    code, out = await _run([exe, "login", "--with-api-key"], env={**clean_env("codex"), "CODEX_HOME": str(folder), "NO_COLOR": "1"},
                           stdin=key + "\n", cwd=folder, timeout=LOGIN_START_TIMEOUT)
    if code != 0:
        raise ConnectError(f"Codex didn't take the key: {explain('codex', out)}")
    _save(athena.db, user_id, "codex", secret=athena.secret_box.encrypt(key), label="Your OpenAI API key",
          status="connected", detail="", checked_at=None)
    athena.db.audit(athena.config.organization_id, by or user_id, "ai.connected", provider="codex", via="api_key", user_id=user_id)
    result = await test(athena, user_id, "codex")
    _prefer_if_unset(athena, user_id, "codex")
    return result


def disconnect(athena: Athena, user_id: str, provider: str, *, by: str | None = None) -> bool:
    """Forget the person's connection: the row (and its encrypted secret) and their folder for it, sign-in files and all."""
    if provider not in PERSONAL:
        raise ConnectError("Pick Claude Code, Codex or Antigravity.")
    if provider == "codex":
        cancel_device_login(athena, user_id)
    if provider == "antigravity":
        cancel_google_login(athena, user_id)
    with athena.db.session() as s:
        row = s.get(AIConnection, (user_id, provider))
        had = row is not None
        if row is not None:
            s.delete(row)
    folder = home(athena.config, user_id, provider)
    if folder.exists():
        shutil.rmtree(folder, ignore_errors=True)
    if stored_preference(athena.db, user_id) == provider:  # their chats move to the other one they connected, if any
        athena.db.kv_set(_PREF_NS, user_id, next((p for p in connected(athena.db, user_id) if p != provider), None))
    if had:
        athena.db.audit(athena.config.organization_id, by or user_id, "ai.disconnected", provider=provider, user_id=user_id)
    return had


# ----- testing ----------------------------------------------------------------------------------------------------------


async def test(athena: Athena, user_id: str, provider: str) -> dict[str, Any]:
    """A tiny run with the person's own sign-in (nothing of Athena's attached). Saves and returns their status."""
    if provider not in PERSONAL:
        raise ConnectError("Pick Claude Code, Codex or Antigravity.")
    _require_allowed(athena, provider)
    row = get(athena.db, user_id, provider)
    if row is None:
        raise ConnectError(f"Connect {PERSONAL_LABELS[provider]} first.")
    if row.status == "pending":
        raise ConnectError("Finish signing in first.")
    exe = binary(athena.config, provider)
    if exe is None:
        words = f"{PERSONAL_LABELS[provider]} isn't installed on the Athena server. Ask an Admin to install `{BINARIES[provider]}`."
        _save(athena.db, user_id, provider, status="problem", detail=words, checked_at=now())
        return _entry(athena, user_id, provider)
    try:
        if provider == "codex":
            await _restore_codex(athena, user_id, exe)
        env = run_env(athena, user_id, provider)
    except PersonalAIError:
        return _entry(athena, user_id, provider)
    full = apply_env(env)
    with tempfile.TemporaryDirectory(prefix="athena-ai-test-") as tmp:
        if provider == "claude-code":
            ok, words = await _test_claude(exe, full, Path(tmp))
        elif provider == "antigravity":
            from .providers import antigravity

            ok, words = await antigravity.check_sign_in(exe, full, Path(env["GEMINI_HOME"] or ""), Path(tmp), TEST_TIMEOUT)
            words = explain(provider, words) if not ok else ""
        else:
            ok, words = await _test_codex(exe, full, Path(tmp))
    _save(athena.db, user_id, provider, status="connected" if ok else "problem", detail="" if ok else words, checked_at=now())
    athena.db.audit(athena.config.organization_id, user_id, "ai.tested", provider=provider, ok=ok, user_id=user_id)
    if ok:
        resume_background(athena, user_id)
    return _entry(athena, user_id, provider)


def _entry(athena: Athena, user_id: str, provider: str) -> dict[str, Any]:
    return next((e for e in status_for(athena, user_id) if e["provider"] == provider),
                {"provider": provider, "name": PERSONAL_LABELS[provider], "state": "none", "words": "Not connected"})


async def _test_claude(exe: str, env: dict[str, str], cwd: Path) -> tuple[bool, str]:
    argv = [exe, "-p", "Reply with the single word OK.", "--output-format", "json", "--tools", "", "--strict-mcp-config",
            "--setting-sources", "local", "--no-session-persistence", "--max-turns", "1"]
    try:
        code, out = await _run(argv, env=env, cwd=cwd, timeout=TEST_TIMEOUT, stderr_too=False)
    except TimeoutError:
        return False, (f"Claude Code didn't answer within {TEST_TIMEOUT:.0f} seconds. Try again; if it keeps happening, "
                       "ask an Admin to check the server can reach Anthropic.")
    result: dict[str, Any] = {}
    for line in out.splitlines():
        with contextlib.suppress(ValueError):
            obj = json.loads(line)
            if isinstance(obj, dict) and obj.get("type") == "result":
                result = obj
    if result and not result.get("is_error") and code == 0:
        return True, ""
    return False, explain("claude-code", str(result.get("result") or "") or out)


async def _test_codex(exe: str, env: dict[str, str], cwd: Path) -> tuple[bool, str]:
    code, out = await _run([exe, "login", "status"], env=env, cwd=cwd, timeout=30)
    if code != 0 or "logged in" not in out.lower() or "not logged in" in out.lower():
        return False, explain("codex", out or "Not logged in")
    argv = [exe, "exec", "--json", "--skip-git-repo-check", "--ephemeral", "--ignore-user-config", "--sandbox", "read-only",
            "-C", str(cwd), "-c", 'approval_policy="never"', "Reply with the single word OK."]
    try:
        code, out = await _run(argv, env=env, cwd=cwd, timeout=TEST_TIMEOUT, stderr_too=True)
    except TimeoutError:
        return False, f"Codex didn't answer within {TEST_TIMEOUT:.0f} seconds. Try again."
    errors, answered = [], False
    for line in out.splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        if ev.get("type") in ("error", "turn.failed"):
            err = ev.get("error") or ev.get("message") or ev
            errors.append(err.get("message", json.dumps(err)) if isinstance(err, dict) else str(err))
        elif ev.get("type") == "item.completed" and (ev.get("item") or {}).get("type") == "agent_message":
            answered = True
    if code == 0 and answered and not errors:
        return True, ""
    return False, explain("codex", " ".join(errors) or out)


async def _restore_codex(athena: Athena, user_id: str, exe: str) -> None:
    """An API-key sign-in whose auth.json went missing (a restored backup, a moved data folder): make it again."""
    row = get(athena.db, user_id, "codex")
    folder = private_dir(athena.config, user_id, "codex")
    if row is None or not row.secret or (folder / "auth.json").exists():
        return
    with contextlib.suppress(Exception):
        key = athena.secret_box.decrypt(row.secret)
        await _run([exe, "login", "--with-api-key"], env={**clean_env("codex"), "CODEX_HOME": str(folder), "NO_COLOR": "1"},
                   stdin=key + "\n", cwd=folder, timeout=LOGIN_START_TIMEOUT)


async def _run(argv: list[str], *, env: dict[str, str], cwd: Path, timeout: float, stdin: str | None = None,
               stderr_too: bool = True) -> tuple[int, str]:
    """Run a CLI to the end: (exit code, its output). Raises TimeoutError after `timeout` seconds (and stops it)."""
    proc = await asyncio.create_subprocess_exec(*argv, cwd=str(cwd), env=env,
                                                stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
                                                stdout=asyncio.subprocess.PIPE,
                                                stderr=asyncio.subprocess.STDOUT if stderr_too else asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(stdin.encode() if stdin is not None else None), timeout)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        with contextlib.suppress(Exception):
            await proc.wait()
        raise
    text = (out or b"").decode(errors="replace")
    if not stderr_too and proc.returncode and err:
        text += "\n" + err.decode(errors="replace")
    return proc.returncode or 0, _ANSI.sub("", text)


# ----- signing in from the browser: shared by Codex (device code) and Antigravity (Google) ------------------------------


async def _stop_login(proc: asyncio.subprocess.Process) -> None:
    """A sign-in that didn't show its link: stop the CLI and wait a moment for it to end."""
    with contextlib.suppress(ProcessLookupError):
        proc.kill()
    with contextlib.suppress(Exception):
        await asyncio.wait_for(proc.wait(), 5)


def _mark_pending(athena: Athena, user_id: str, provider: str, label: str) -> None:
    row = get(athena.db, user_id, provider)
    if row is None or row.status != "connected":  # an existing sign-in keeps working until the new one replaces it
        _save(athena.db, user_id, provider, secret=None, label=label, status="pending",
              detail="Waiting for you to sign in", checked_at=None)


def _cancel_login(athena: Athena, user_id: str, logins: dict[tuple[str, str], Any], provider: str) -> None:
    """Stop a sign-in in progress; a connection that only waited for it goes away, a working one stays."""
    login = logins.pop(_key(athena, user_id), None)
    if login is None:
        return
    login.state = "cancelled"
    if login.proc.returncode is None:
        with contextlib.suppress(ProcessLookupError):
            login.proc.kill()
    if login.task is not None and not login.task.done():
        login.task.cancel()
    row = get(athena.db, user_id, provider)
    if row is not None and row.status == "pending":
        with athena.db.session() as s:
            r = s.get(AIConnection, (user_id, provider))
            if r is not None:
                s.delete(r)


# ----- Codex: Sign in with ChatGPT (device code) -------------------------------------------------------------------------


@dataclass
class DeviceLogin:
    user_id: str
    proc: asyncio.subprocess.Process
    url: str = ""
    code: str = ""
    started_at: datetime = field(default_factory=now)
    state: str = "waiting"  # waiting | connected | expired | failed | cancelled
    detail: str = ""
    task: asyncio.Task[Any] | None = None

    @property
    def expires_at(self) -> datetime:
        return self.started_at + timedelta(seconds=DEVICE_TIMEOUT)


_DEVICE: dict[tuple[str, str], DeviceLogin] = {}  # (data_dir, user id) → their sign-in in progress


def _key(athena: Athena, user_id: str) -> tuple[str, str]:
    return str(Path(athena.config.data_dir).expanduser().resolve()), user_id


def _device_state(athena: Athena, user_id: str) -> dict[str, Any] | None:
    login = _DEVICE.get(_key(athena, user_id))
    if login is None:
        return None
    return {"state": login.state, "url": login.url, "code": login.code, "detail": login.detail,
            "expires_at": login.expires_at.isoformat() + "Z",
            "minutes_left": max(0, int((login.expires_at - now()).total_seconds() // 60))}


def parse_device_output(text: str) -> tuple[str, str]:
    """The verification link and the one-time code from `codex login --device-auth`'s output ("" when not there yet)."""
    clean = _ANSI.sub("", text)
    url = next((u.rstrip(".,)") for u in _URL.findall(clean)), "")
    after = clean.split("one-time code", 1)[1] if "one-time code" in clean else clean
    code = next(iter(_CODE.findall(after)), "")
    return url, code


async def start_codex_device_login(athena: Athena, user_id: str) -> dict[str, Any]:
    """Start "Sign in with ChatGPT": `codex login --device-auth` in the person's CODEX_HOME, in the background.
    Returns the link and the one-time code to show them; codex_login_status says when they finished."""
    _require_allowed(athena, "codex")
    exe = _require_binary(athena, "codex")
    current = _DEVICE.get(_key(athena, user_id))
    if current is not None and current.state == "waiting" and current.proc.returncode is None:
        return _device_state(athena, user_id) or {}
    folder = private_dir(athena.config, user_id, "codex")
    proc = await asyncio.create_subprocess_exec(exe, "login", "--device-auth", cwd=str(folder),
                                                env={**clean_env("codex"), "CODEX_HOME": str(folder), "NO_COLOR": "1"},
                                                stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                                                stderr=asyncio.subprocess.STDOUT)
    assert proc.stdout is not None
    login = DeviceLogin(user_id=user_id, proc=proc)
    seen = ""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + LOGIN_START_TIMEOUT
    try:
        while not (login.url and login.code):
            left = deadline - loop.time()
            if left <= 0:
                raise TimeoutError
            chunk = await asyncio.wait_for(proc.stdout.read(4096), left)
            if not chunk:
                break
            seen += chunk.decode(errors="replace")
            login.url, login.code = parse_device_output(seen)
    except TimeoutError:
        pass
    if not (login.url and login.code):
        await _stop_login(proc)
        tail = " ".join(_ANSI.sub("", seen).split())[-200:]
        raise ConnectError("Codex didn't show a sign-in code" + (f": {tail}" if tail else ". Try again in a minute."))
    _mark_pending(athena, user_id, "codex", "Your ChatGPT plan")
    _DEVICE[_key(athena, user_id)] = login
    login.task = asyncio.create_task(_finish_device_login(athena, login))
    return _device_state(athena, user_id) or {}


async def _finish_device_login(athena: Athena, login: DeviceLogin) -> None:
    proc = login.proc
    assert proc.stdout is not None
    tail = ""

    async def drain() -> None:
        nonlocal tail
        while chunk := await proc.stdout.read(4096):  # type: ignore[union-attr]
            tail = (tail + chunk.decode(errors="replace"))[-2000:]

    try:
        await asyncio.wait_for(asyncio.gather(drain(), proc.wait()), DEVICE_TIMEOUT)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        login.state, login.detail = "expired", "The code expired before you signed in. Start again."
    except asyncio.CancelledError:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        login.state = "cancelled"
        raise
    else:
        if login.state == "cancelled":
            return
        if proc.returncode == 0 and await _codex_signed_in(athena, login.user_id):
            login.state = "connected"
            _save(athena.db, login.user_id, "codex", secret=None, label="Your ChatGPT plan", status="connected", detail="",
                  checked_at=now())
            athena.db.audit(athena.config.organization_id, login.user_id, "ai.connected", provider="codex", via="chatgpt",
                            user_id=login.user_id)
            resume_background(athena, login.user_id)
            _prefer_if_unset(athena, login.user_id, "codex")
            return
        login.state = "failed"
        login.detail = explain("codex", " ".join(_ANSI.sub("", tail).split())[-300:] or "the sign-in didn't finish")
    row = get(athena.db, login.user_id, "codex")
    if row is not None and row.status == "pending":
        _save(athena.db, login.user_id, "codex", status="problem", detail=login.detail, checked_at=now())


async def _codex_signed_in(athena: Athena, user_id: str) -> bool:
    exe = binary(athena.config, "codex")
    if exe is None:
        return False
    folder = home(athena.config, user_id, "codex")
    try:
        code, out = await _run([exe, "login", "status"], env={**clean_env("codex"), "CODEX_HOME": str(folder), "NO_COLOR": "1"},
                               cwd=folder, timeout=30)
    except TimeoutError:
        return False
    return code == 0 and "logged in" in out.lower() and "not logged in" not in out.lower()


async def codex_login_status(athena: Athena, user_id: str) -> dict[str, Any]:
    """Where "Sign in with ChatGPT" is: waiting (with the link and code), connected, expired, failed, or none."""
    state = _device_state(athena, user_id)
    if state is not None:
        return state
    row = get(athena.db, user_id, "codex")
    if row is None:
        return {"state": "none"}
    if row.status == "pending":  # the server restarted while the person was signing in
        if await _codex_signed_in(athena, user_id):
            _save(athena.db, user_id, "codex", status="connected", detail="", checked_at=now())
            return {"state": "connected"}
        return {"state": "expired", "detail": "Start the sign-in again."}
    return {"state": "connected" if row.status == "connected" else "failed", "detail": row.detail}


def cancel_device_login(athena: Athena, user_id: str) -> None:
    _cancel_login(athena, user_id, _DEVICE, "codex")


# ----- Antigravity: Sign in with Google (`agy acp --login`) --------------------------------------------------------------

GOOGLE_FINISH_TIMEOUT = 60.0  # seconds for agy to trade the pasted code for its sign-in
GOOGLE_SETTLE_SECONDS = 3.0  # once the sign-in file is written, how long agy may take to end on its own


@dataclass
class GoogleLogin:
    user_id: str
    proc: asyncio.subprocess.Process
    url: str = ""
    started_at: datetime = field(default_factory=now)
    started: float = field(default_factory=time.time)  # for comparing with the sign-in file's time
    state: str = "waiting"  # waiting | finishing | connected | expired | failed | cancelled
    detail: str = ""
    task: asyncio.Task[Any] | None = None
    output: list[str] = field(default_factory=list)

    @property
    def expires_at(self) -> datetime:
        return self.started_at + timedelta(seconds=DEVICE_TIMEOUT)


_GOOGLE: dict[tuple[str, str], GoogleLogin] = {}  # (data_dir, user id) → their sign-in in progress


def _google_state(athena: Athena, user_id: str) -> dict[str, Any] | None:
    login = _GOOGLE.get(_key(athena, user_id))
    if login is None:
        return None
    return {"state": login.state, "url": login.url, "detail": login.detail, "expires_at": login.expires_at.isoformat() + "Z",
            "minutes_left": max(0, int((login.expires_at - now()).total_seconds() // 60))}


def _google_env(folder: Path) -> dict[str, str]:
    from .providers import antigravity

    return {**clean_env("antigravity"), "NO_COLOR": "1", "HOME": str(folder), **antigravity.profile_env(folder)}


async def start_google_login(athena: Athena, user_id: str) -> dict[str, Any]:
    """Start "Sign in with Google" for the person's Antigravity: `agy acp --login` in their own GEMINI_HOME, in the
    background. Returns the Google link to show them; finish_google_login takes the code Antigravity's page shows."""
    from .providers import antigravity

    _require_allowed(athena, "antigravity")
    exe = _require_binary(athena, "antigravity")
    current = _GOOGLE.get(_key(athena, user_id))
    if current is not None and current.state == "waiting" and current.proc.returncode is None:
        return _google_state(athena, user_id) or {}
    cancel_google_login(athena, user_id)
    folder = private_dir(athena.config, user_id, "antigravity")
    antigravity.prepare_profile(folder)
    started = time.time()
    proc = await asyncio.create_subprocess_exec(exe, "acp", "--login", cwd=str(folder), env=_google_env(folder),
                                                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                                                stderr=asyncio.subprocess.STDOUT)
    assert proc.stdout is not None
    login = GoogleLogin(user_id=user_id, proc=proc, started=started)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + LOGIN_START_TIMEOUT
    try:
        while not login.url:
            left = deadline - loop.time()
            if left <= 0:
                raise TimeoutError
            line = await asyncio.wait_for(proc.stdout.readline(), left)
            if not line:
                break
            text = _ANSI.sub("", line.decode(errors="replace")).strip()
            login.url = antigravity.parse_login_link(text) or ""
            if not login.url and text:
                login.output.append(text)
    except TimeoutError:
        pass
    if not login.url:
        await _stop_login(proc)
        tail = " ".join(" ".join(login.output).split())[-200:]
        raise ConnectError("Antigravity didn't show a Google sign-in link" + (f": {tail}" if tail else ". Try again in a minute."))
    _mark_pending(athena, user_id, "antigravity", "Your Google account")
    _GOOGLE[_key(athena, user_id)] = login
    login.task = asyncio.create_task(_expire_google_login(athena, login))
    return _google_state(athena, user_id) or {}


async def _expire_google_login(athena: Athena, login: GoogleLogin) -> None:
    """The person never came back with a code: stop waiting for it."""
    await asyncio.sleep(DEVICE_TIMEOUT)
    if login.state == "waiting":
        login.state, login.detail = "expired", "The sign-in expired before you pasted the code. Start again."
        with contextlib.suppress(ProcessLookupError):
            login.proc.kill()
        row = get(athena.db, login.user_id, "antigravity")
        if row is not None and row.status == "pending":
            _save(athena.db, login.user_id, "antigravity", status="problem", detail=login.detail, checked_at=now())


async def finish_google_login(athena: Athena, user_id: str, pasted: str) -> dict[str, Any]:
    """Give agy the code Antigravity's page showed the person (or that page's address), and wait for it to sign in.
    The code is passed on once and never kept. Returns where the sign-in is."""
    from .providers import antigravity

    login = _GOOGLE.get(_key(athena, user_id))
    if login is None or login.state != "waiting" or login.proc.returncode is not None:
        raise ConnectError("Start Sign in with Google first.")
    answer = antigravity.login_answer(login.url, pasted)
    if answer is None:
        raise ConnectError("That isn't the code from the Antigravity page. Copy the code it shows after you sign in, "
                           "or that page's whole address.")
    login.state = "finishing"
    proc = login.proc
    folder = home(athena.config, user_id, "antigravity")
    assert proc.stdin is not None and proc.stdout is not None

    async def token_written() -> None:
        while not antigravity.signed_in_since(folder, login.started):
            await asyncio.sleep(0.2)

    # Signed in means agy wrote its sign-in file after this sign-in started, whatever its exit code says (and it may
    # stay running a while after): wait for that file or for agy to end, whichever comes first.
    ended: asyncio.Future[Any] | None = None
    written: asyncio.Future[Any] | None = None
    try:
        proc.stdin.write((answer + "\n").encode())
        await proc.stdin.drain()
        proc.stdin.close()
        ended = asyncio.ensure_future(proc.communicate())
        written = asyncio.ensure_future(token_written())
        await asyncio.wait({ended, written}, timeout=GOOGLE_FINISH_TIMEOUT, return_when=asyncio.FIRST_COMPLETED)
        if written.done() and not ended.done():  # give agy a moment to finish writing, then stop it
            await asyncio.wait({ended}, timeout=GOOGLE_SETTLE_SECONDS)
    except (BrokenPipeError, ConnectionResetError):
        pass
    finally:
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
        for task in (written, ended):
            if task is not None and not task.done():
                task.cancel()
        with contextlib.suppress(BaseException):
            await asyncio.gather(*(t for t in (written, ended) if t is not None), return_exceptions=True)
        if ended is not None and ended.done() and not ended.cancelled() and ended.exception() is None:
            login.output.append(_ANSI.sub("", (ended.result()[0] or b"").decode(errors="replace")))
        with contextlib.suppress(Exception):
            await asyncio.wait_for(proc.wait(), 5)
    if login.task is not None and not login.task.done():
        login.task.cancel()
    if antigravity.signed_in_since(folder, login.started):
        login.state, login.detail = "connected", ""
        _save(athena.db, user_id, "antigravity", secret=None, label="Your Google account", status="connected", detail="",
              checked_at=now())
        athena.db.audit(athena.config.organization_id, user_id, "ai.connected", provider="antigravity", via="google",
                        user_id=user_id)
        resume_background(athena, user_id)
        _prefer_if_unset(athena, user_id, "antigravity")
        _GOOGLE.pop(_key(athena, user_id), None)
        return {"state": "connected"}
    login.state = "failed"
    # agy's own words aren't shown: they may repeat the code the person pasted.
    login.detail = "Google didn't take that code, so Antigravity isn't signed in. Start Sign in with Google again."
    row = get(athena.db, user_id, "antigravity")
    if row is not None and row.status == "pending":
        _save(athena.db, user_id, "antigravity", status="problem", detail=login.detail, checked_at=now())
    return {"state": "failed", "detail": login.detail}


def google_login_status(athena: Athena, user_id: str) -> dict[str, Any]:
    """Where "Sign in with Google" is: waiting (with the link), connected, expired, failed, or none."""
    from .providers import antigravity

    state = _google_state(athena, user_id)
    if state is not None:
        return state
    row = get(athena.db, user_id, "antigravity")
    if row is None:
        return {"state": "none"}
    if row.status == "pending":  # the server restarted while the person was signing in
        if antigravity.signed_in(home(athena.config, user_id, "antigravity")):
            _save(athena.db, user_id, "antigravity", status="connected", detail="", checked_at=now())
            return {"state": "connected"}
        return {"state": "expired", "detail": "Start the sign-in again."}
    return {"state": "connected" if row.status == "connected" else "failed", "detail": row.detail}


def cancel_google_login(athena: Athena, user_id: str) -> None:
    _cancel_login(athena, user_id, _GOOGLE, "antigravity")
