"""First-run setup (PRD R1): the wizard's state, its one-time setup token, and the settings it keeps in the database.

Order: admin account → model provider → organization and team name → users → first team channel → first customer
channel → first product. Every step but the first can be skipped and revisited.

- Before any Admin exists, only someone holding the setup token (printed once to the log at startup, or by
  `athena setup-token`) can create the first Admin. The token is stored hashed and dies once used.
- What athena.yaml sets stays managed there: the model and organization steps only fill in what it leaves out.
  Their values live in kv `setup/*`, with the model's API key encrypted by the server key, and are applied at startup.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import secrets
from typing import TYPE_CHECKING, Any

from .config import ModelConfig, ProviderName

if TYPE_CHECKING:
    from .config import Config
    from .db import Database
    from .runtime import Athena
    from .secretbox import SecretBox

log = logging.getLogger("athena.setup")

STEPS = (
    ("admin", "Admin account"),
    ("model", "Model provider"),
    ("organization", "Organization"),
    ("users", "People"),
    ("team_channel", "Team channel"),
    ("customer_channel", "Customer channel"),
    ("product", "First product"),
)
KEY_ENV = "ATHENA_SETUP_MODEL_KEY"  # where the wizard's model key is handed to the provider, in this process only
PROVIDERS: dict[str, dict[str, Any]] = {
    "anthropic": {"label": "Anthropic API", "key": True, "name": "claude-sonnet-5-5"},
    "openrouter": {"label": "OpenRouter", "key": True, "name": "anthropic/claude-sonnet-5.5"},
    "openai": {"label": "OpenAI-compatible or local (Ollama, vLLM, …)", "key": False, "base_url": True, "name": ""},
    "claude-code": {"label": "Claude Code (this server's Claude login)", "key": False, "name": ""},
    "codex": {"label": "Codex (this server's Codex login)", "key": False, "name": ""},
}


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class Setup:
    def __init__(self, db: Database, config: Config, box: SecretBox):
        self.db = db
        self.config = config
        self.box = box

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

    # ----- the first Admin --------------------------------------------------------------

    def issue_token(self) -> str:
        token = secrets.token_urlsafe(18)
        self.db.kv_set("setup", "token", _hash(token))
        return token

    def token_ok(self, token: str | None) -> bool:
        stored = self.db.kv_get("setup", "token")
        return bool(stored and token and hmac.compare_digest(stored, _hash(token)))

    def burn_token(self) -> None:
        self.db.kv_set("setup", "token", None)

    # ----- model and organization (kept in the database, applied at startup) -------------

    def yaml_sets_model(self) -> bool:
        return "model" in self.config.model_fields_set

    def yaml_sets_org(self) -> bool:
        return "organization_name" in self.config.model_fields_set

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
        self.db.audit(self.config.organization_id, by, "setup.model_saved", provider=provider, name=row["name"])

    def save_org(self, *, organization_name: str, team_name: str, by: str) -> None:
        if self.yaml_sets_org():
            raise ValueError("the organization is set in athena.yaml; change it there")
        self.db.kv_set("setup", "organization", {"organization_name": organization_name.strip()[:200],
                                                 "team_name": team_name.strip()[:200] or "Support Team"})
        self.db.audit(self.config.organization_id, by, "setup.organization_saved")

    def apply(self) -> bool:
        """Put the wizard's model and organization into the running config (unless athena.yaml set them). True when
        the model changed, so the caller rebuilds the brain."""
        org = self.db.kv_get("setup", "organization")
        if org and not self.yaml_sets_org():
            self.config.organization_name = org.get("organization_name", "")
            if "team_name" not in self.config.policy.model_fields_set:
                self.config.policy.team_name = org.get("team_name") or self.config.policy.team_name
        row = self.db.kv_get("setup", "model")
        if not row or self.yaml_sets_model():
            return False
        provider: ProviderName = row["provider"]
        update: dict[str, Any] = {"provider": provider, "name": row.get("name") or None, "base_url": row.get("base_url") or None,
                                  "api_key_env": None}
        if row.get("key"):
            os.environ[KEY_ENV] = self.box.decrypt(row["key"])
            update["api_key_env"] = KEY_ENV
        self.config.model = ModelConfig(**{**self.config.model.model_dump(), **update})
        return True

    def model_row(self) -> dict[str, Any]:
        row = dict(self.db.kv_get("setup", "model", {}) or {})
        row["has_key"] = bool(row.pop("key", None))
        return row


def announce_token(athena: Athena) -> str | None:
    """At startup with accounts on and no Admin yet: a fresh setup token in the log, once per start."""
    if athena.accounts is None or athena.setup is None or athena.accounts.admins_with_password():
        return None
    token = athena.setup.issue_token()
    url = f"{athena.config.web.public_url.rstrip('/')}/setup?token={token}"
    log.warning("No Admin yet. Open %s to create one (the link works once), or run `athena users add … --role admin`.", url)
    return token
