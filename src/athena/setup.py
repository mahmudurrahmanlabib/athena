"""First-run setup (PRD R1): the wizard's state, its one-time setup token, and the settings it keeps in the database.

The admin sees five steps (WIZARD): your account → workspace & people → connections → tools & MCP →
first product. Each is made of the parts recorded in kv `setup/state` (STEPS), so older installs and the API keep
their keys. Every step but the first can be skipped and revisited.

- Before any Admin exists, only someone holding the setup token (printed once to the log at startup, or by
  `athena setup-token`) can create the first Admin. The token is stored hashed with the time it was made, works for a
  day, and dies once used or as soon as any Admin exists (one from athena.yaml without a password counts).
- Settings → Background's Team AI saves the model through the dashboard's override of athena.yaml (config_layer.py), its key in the
  .env beside it. The organization, time zone and approval steps fill in only what athena.yaml (and the override) leave
  out; their values live in kv `setup/*` and are applied at startup and again whenever the wizard saves. An older
  install's model in kv `setup/model` still applies until the Team AI is saved again.
- MCP servers added on the Tools & MCP step live in mcp_store.py and join config.mcp_servers here.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import secrets
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import select

from .config import ModelConfig, ProviderName
from .db import now
from .db_accounts import User
from .mcp_store import McpStore

if TYPE_CHECKING:
    from .config import Config
    from .db import Database
    from .runtime import Athena
    from .secretbox import SecretBox

log = logging.getLogger("athena.setup")

# The parts recorded in kv setup/state, in order. Their ids are stable: the API and older installs use them.
STEPS = (
    ("admin", "Admin account"),
    ("organization", "Organization"),
    ("users", "People"),
    ("team_channel", "Team channel"),
    ("customer_channel", "Customer channel"),
    ("tools", "Tools & MCP"),
    ("product", "First product"),
)
# The six steps the admin sees: id (also its page, /setup/<id>), title, the line under it, icon, and its parts.
WIZARD = (
    ("account", "Your account", "Admin and two-factor", "user", ("admin",)),
    ("workspace", "Workspace & people", "Organization, roles, levels", "users", ("organization", "users")),
    ("connections", "Connections", "Team chat, inboxes, monitors", "plug", ("team_channel", "customer_channel")),
    ("tools", "Tools & MCP", "What Athena can reach", "server", ("tools",)),
    ("product", "First product", "Learn it, then hand it over", "package", ("product",)),
)
WIZARD_IDS = tuple(w[0] for w in WIZARD)
KEY_ENV = "ATHENA_SETUP_MODEL_KEY"  # where the wizard's model key is handed to the provider, in this process only
PROVIDERS: dict[str, dict[str, Any]] = {
    "anthropic": {"label": "Anthropic API", "key": True, "name": "claude-sonnet-5-5"},
    "openrouter": {"label": "OpenRouter", "key": True, "name": "anthropic/claude-sonnet-5.5"},
    "openai": {"label": "OpenAI-compatible or local (Ollama, vLLM, …)", "key": False, "base_url": True, "name": ""},
    "claude-code": {"label": "Claude Code (this server's Claude login)", "key": False, "name": ""},
    "codex": {"label": "Codex (this server's Codex login)", "key": False, "name": ""},
}

# What the brain step's Model field suggests per provider (any other id can be typed). From docs/PROVIDERS.md.
KNOWN_MODELS: dict[str, tuple[str, ...]] = {
    "anthropic": ("claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5"),
    "openrouter": ("anthropic/claude-opus-5.5", "anthropic/claude-sonnet-5.5", "anthropic/claude-haiku-5.5",
                   "openai/gpt-6.1-sol"),
    "openai": ("qwen3:32b", "llama3.3:70b"),
    "claude-code": ("claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5"),
    "codex": ("gpt-6.1-sol",),
}


TOKEN_TTL = timedelta(hours=24)  # how long a setup link works


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def step_state(states: list[str | None]) -> str | None:
    """A wizard step from its parts: None until every part was visited; then done if any part is done, else skipped."""
    if not states or any(s is None for s in states):
        return None
    return "done" if "done" in states else "skipped"


class Setup:
    def __init__(self, db: Database, config: Config, box: SecretBox):
        self.db = db
        self.config = config
        self.box = box
        self.mcp = McpStore(db, box, config.organization_id)
        # What the wizard itself put into the config, so "set in athena.yaml" still means athena.yaml.
        self._applied: set[str] = set()
        self._wizard_model = False  # the running config has the wizard's model in it
        self._base_model = config.model.model_copy()
        self._yaml_mcp = list(config.mcp_servers)

    # ----- progress -------------------------------------------------------------------

    def state(self) -> dict[str, Any]:
        return self.db.kv_get("setup", "state", {}) or {}

    def mark(self, step: str, how: str = "done") -> None:
        st = self.state()
        st[step] = how  # done | skipped
        self.db.kv_set("setup", "state", st)

    def complete(self) -> bool:
        st = self.state()
        return all(step in st for step, _ in STEPS)

    def next_step(self) -> str | None:
        st = self.state()
        return next((step for step, _ in STEPS if step not in st), None)

    def wizard(self) -> list[dict[str, Any]]:
        """The five steps with their state (None, done or skipped) and their parts."""
        st = self.state()
        labels = dict(STEPS)
        return [{"id": wid, "title": title, "sub": sub, "icon": icon, "href": f"/setup/{wid}",
                 "state": step_state([st.get(p) for p in parts]),
                 "parts": [{"id": p, "label": labels[p], "state": st.get(p)} for p in parts]}
                for wid, title, sub, icon, parts in WIZARD]

    def next_wizard_step(self) -> str | None:
        return next((w["id"] for w in self.wizard() if w["state"] is None), None)

    # ----- the first Admin --------------------------------------------------------------

    def issue_token(self) -> str:
        token = secrets.token_urlsafe(18)
        self.db.kv_set("setup", "token", {"hash": _hash(token), "at": now().isoformat()})
        return token

    def admin_exists(self) -> bool:
        """Any enabled Admin account, with a password or not: then first-run setup is over."""
        with self.db.session() as s:
            return s.scalars(select(User.id).where(User.role == "admin", User.disabled.is_(False)).limit(1)).first() is not None

    def token_ok(self, token: str | None) -> bool:
        """The setup link's token, if it is the latest one, less than a day old, and no Admin exists yet."""
        stored = self.db.kv_get("setup", "token")
        if stored and self.admin_exists():  # an Admin came some other way (athena.yaml, the CLI, the console)
            self.burn_token()
            return False
        if not isinstance(stored, dict) or not token:  # an older install's token has no time: it has expired
            return False
        try:
            made = datetime.fromisoformat(str(stored.get("at")))
        except ValueError:
            return False
        return now() - made <= TOKEN_TTL and hmac.compare_digest(str(stored.get("hash") or ""), _hash(token))

    def burn_token(self) -> None:
        self.db.kv_set("setup", "token", None)

    # ----- what athena.yaml manages ------------------------------------------------------

    def yaml_sets(self, field: str) -> bool:
        return field in self.config.model_fields_set and field not in self._applied

    def yaml_sets_policy(self, field: str) -> bool:
        return field in self.config.policy.model_fields_set and f"policy.{field}" not in self._applied

    def yaml_sets_model(self) -> bool:
        return self.yaml_sets("model")

    def yaml_sets_org(self) -> bool:
        return self.yaml_sets("organization_name")

    # ----- model and organization (kept in the database, applied at startup) -------------

    def save_model(self, *, provider: str, name: str = "", base_url: str = "", api_key: str = "", by: str) -> None:
        if self.yaml_sets_model():
            raise ValueError("the model is set in athena.yaml; change it there")
        if provider not in PROVIDERS:
            raise ValueError(f"provider must be one of: {', '.join(PROVIDERS)}")
        if PROVIDERS[provider].get("base_url") and not base_url.startswith(("http://", "https://")):
            raise ValueError("enter the endpoint's URL, such as http://localhost:11434/v1")
        current = self.db.kv_get("setup", "model", {}) or {}
        row = {"provider": provider, "name": name.strip(), "base_url": base_url.strip()}
        if api_key.strip():
            row["key"] = self.box.encrypt(api_key.strip())
        elif current.get("provider") == provider and current.get("key"):
            row["key"] = current["key"]  # left blank: keep the stored key
        elif PROVIDERS[provider]["key"]:
            raise ValueError(f"{PROVIDERS[provider]['label']} needs an API key")
        self.db.kv_set("setup", "model", row)
        self.db.kv_set("setup", "model_test", None)  # a new model hasn't been tested yet
        self.db.audit(self.config.organization_id, by, "setup.model_saved", provider=provider, name=row["name"])

    def forget_model(self, *, by: str) -> None:
        """Supervisor only: drop the wizard's model (and its key), so Athena runs on what athena.yaml says, or none."""
        if self.yaml_sets_model():
            raise ValueError("the model is set in athena.yaml; change it there")
        if self.db.kv_get("setup", "model"):
            self.db.kv_set("setup", "model", None)
            self.db.kv_set("setup", "model_test", None)
            self.db.audit(self.config.organization_id, by, "setup.model_removed")

    def save_org(self, *, organization_name: str, team_name: str, by: str, timezone: str | None = None) -> None:
        if self.yaml_sets_org():
            raise ValueError("the organization is set in athena.yaml; change it there")
        row = {"organization_name": organization_name.strip()[:200], "team_name": team_name.strip()[:200] or "Support Team"}
        if timezone is not None and timezone.strip() and not self.yaml_sets("timezone"):
            try:
                ZoneInfo(timezone.strip())
            except (ZoneInfoNotFoundError, ValueError):
                raise ValueError(f"{timezone.strip()} isn't a time zone; use a name such as Asia/Dhaka or Europe/Berlin") from None
            row["timezone"] = timezone.strip()
        elif (self.db.kv_get("setup", "organization") or {}).get("timezone"):
            row["timezone"] = self.db.kv_get("setup", "organization")["timezone"]
        self.db.kv_set("setup", "organization", row)
        self.db.audit(self.config.organization_id, by, "setup.organization_saved")

    def save_approvals(self, *, templated_on_own: bool, auto_acknowledge: bool, by: str) -> None:
        """How far Athena goes alone: L2 work (acknowledgments, tickets, team notices) by policy or by a person, and
        whether new cases get an automatic acknowledgment. Customer replies (L3+) always wait for a person."""
        row = {}
        if not self.yaml_sets_policy("auto_allowed_up_to"):
            row["auto_allowed_up_to"] = 2 if templated_on_own else 1
        if not self.yaml_sets_policy("auto_acknowledge"):
            row["auto_acknowledge"] = bool(auto_acknowledge)
        if row:
            self.db.kv_set("setup", "approvals", row)
            self.db.audit(self.config.organization_id, by, "setup.approvals_saved", **row)

    def apply(self) -> bool:
        """Put the wizard's settings into the running config (unless athena.yaml set them). True when the model changed,
        so the caller rebuilds the brain."""
        org = self.db.kv_get("setup", "organization")
        if org and not self.yaml_sets_org():
            self.config.organization_name = org.get("organization_name", "")
            self._applied.add("organization_name")
            if not self.yaml_sets_policy("team_name"):
                self.config.policy.team_name = org.get("team_name") or self.config.policy.team_name
                self._applied.add("policy.team_name")
            if org.get("timezone") and not self.yaml_sets("timezone"):
                self.config.timezone = org["timezone"]
                self._applied.add("timezone")
        for key, value in (self.db.kv_get("setup", "approvals") or {}).items():
            if key in ("auto_allowed_up_to", "auto_acknowledge") and not self.yaml_sets_policy(key):
                setattr(self.config.policy, key, value)
                self._applied.add(f"policy.{key}")
        self._apply_mcp()
        if self.yaml_sets_model():
            return False
        row = self.db.kv_get("setup", "model")
        if not row:
            if not self._wizard_model:
                return False
            self.config.model = self._base_model.model_copy()  # the wizard's model was removed: back to athena.yaml's
            self._wizard_model = False  # ("model" stays in _applied: the wizard set it, not athena.yaml)
            return True
        provider: ProviderName = row["provider"]
        update: dict[str, Any] = {"provider": provider, "name": row.get("name") or None, "base_url": row.get("base_url") or None,
                                  "api_key_env": None}
        if row.get("key"):
            os.environ[KEY_ENV] = self.box.decrypt(row["key"])
            update["api_key_env"] = KEY_ENV
        self.config.model = ModelConfig(**{**self._base_model.model_dump(), **update})
        self._applied.add("model")
        self._wizard_model = True
        return True

    def adopt(self, changed: list[str]) -> None:
        """The dashboard's override just changed these settings in the running config (config_layer.apply_live). What
        athena.yaml or the override sets is theirs from now on; what neither sets is the wizard's to fill again."""
        for key in ("organization_name", "timezone"):
            if key in changed:
                self._applied.discard(key)
        if "policy" in changed:
            self._applied -= {f for f in self._applied if f.startswith("policy.")}
        if "model" in changed:
            self._applied.discard("model")
            self._wizard_model = False
            self._base_model = self.config.model.model_copy()

    def _apply_mcp(self) -> None:
        stored = self.mcp.configs()
        if not stored and "mcp_servers" not in self._applied:
            return
        yaml_names = {m.name for m in self._yaml_mcp}
        self.config.mcp_servers = self._yaml_mcp + [m for m in stored if m.name not in yaml_names]
        self._applied.add("mcp_servers")

    def model_row(self) -> dict[str, Any]:
        row = dict(self.db.kv_get("setup", "model", {}) or {})
        row["has_key"] = bool(row.pop("key", None))
        return row

    def rotate_key(self) -> int:
        """Re-encrypt the wizard's model key and the MCP headers with the first key in ATHENA_SECRET_KEY."""
        n = self.mcp.rotate_key()
        row = self.db.kv_get("setup", "model")
        if row and row.get("key"):
            self.db.kv_set("setup", "model", {**row, "key": self.box.rotate(row["key"])})
            n += 1
        return n

    # ----- the model's test call ------------------------------------------------------------

    def record_model_test(self, result: dict[str, Any] | None) -> None:
        self.db.kv_set("setup", "model_test", result)

    def model_test(self) -> dict[str, Any] | None:
        return self.db.kv_get("setup", "model_test")


def announce_token(athena: Athena) -> str | None:
    """At startup with accounts on and no Admin yet: a fresh setup token in the log, once per start. Once any Admin
    exists (athena.yaml's too, even without a password) there is none, and an old one is burnt."""
    if athena.accounts is None or athena.setup is None:
        return None
    if athena.accounts.admins():
        athena.setup.burn_token()
        return None
    token = athena.setup.issue_token()
    url = f"{athena.config.web.public_url.rstrip('/')}/setup?token={token}"
    log.warning("No Admin yet. Open %s to create one (the link works once), or run `athena users add … --role admin`.", url)
    return token
