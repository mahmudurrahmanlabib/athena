"""Linking a person's GitHub account, so "File as me" files the issue under their name (PRD R12).

Two ways in: paste a fine-grained personal token, or the OAuth device flow (needs `oauth_client_id` on the github
connector: a GitHub OAuth app with device flow enabled). Either way the token is checked against GitHub, then stored
encrypted with the server key. Encryption is Phase 3's `athena.secretbox` (ATHENA_SECRET_KEY): until it is available
linking reports that clearly, and "File as me" falls back to filing as Athena.
"""

from __future__ import annotations

from typing import Any

import httpx

from .db import now
from .db_github import GitHubLink

API = "https://api.github.com"
DEVICE_CODE_URL = "https://github.com/login/device/code"
TOKEN_URL = "https://github.com/login/oauth/access_token"
DEVICE_SCOPE = "repo"


class GitHubLinkError(Exception):
    pass


def default_box(data_dir: str) -> Any:
    """The server's SecretBox. Phase 3 A1 ships it; until then linking explains why it can't store tokens yet."""
    try:
        from .secretbox import SecretBox  # type: ignore[import-not-found]
    except ImportError as e:  # TODO(phase3 secrets): remove once athena.secretbox has merged
        raise GitHubLinkError("linking GitHub accounts needs encrypted storage (athena.secretbox, Phase 3), which this "
                              "build doesn't have yet. Issues are filed as Athena until then.") from e
    return SecretBox.from_env(data_dir)


class GitHubLinks:
    def __init__(self, db: Any, config: Any, *, box: Any = None, http: httpx.AsyncClient | None = None):
        self.db = db
        self.config = config
        self._box = box
        self._http = http

    @property
    def box(self) -> Any:
        if self._box is None:
            self._box = default_box(self.config.data_dir)
        return self._box

    @property
    def http(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient(timeout=20.0, headers={"User-Agent": "Athena-Support/0.2"})
        return self._http

    # ----- the store ------------------------------------------------------------------------

    def get(self, principal_id: str) -> GitHubLink | None:
        with self.db.session() as s:
            return s.get(GitHubLink, principal_id)

    def token_for(self, principal_id: str | None) -> str | None:
        """The person's token, or None (not linked, or no encryption available to read it)."""
        if not principal_id:
            return None
        link = self.get(principal_id)
        if link is None:
            return None
        try:
            token = self.box.decrypt(link.token)
        except Exception:  # noqa: BLE001  (no box yet, or a rotated key: fall back to filing as Athena)
            return None
        with self.db.session() as s:
            row = s.get(GitHubLink, principal_id)
            if row is not None:
                row.last_used_at = now()
        return token

    def unlink(self, principal_id: str) -> bool:
        with self.db.session() as s:
            row = s.get(GitHubLink, principal_id)
            if row is None:
                return False
            s.delete(row)
        self.db.audit(self.config.organization_id, principal_id, "github.unlinked")
        return True

    async def link_token(self, principal_id: str, token: str, *, method: str = "token") -> GitHubLink:
        token = token.strip()
        if not token:
            raise GitHubLinkError("paste a GitHub token")
        login, scopes = await self.whoami(token)
        encrypted = self.box.encrypt(token)
        with self.db.session() as s:
            row = s.get(GitHubLink, principal_id)
            if row is None:
                row = GitHubLink(principal_id=principal_id, token=encrypted)
                s.add(row)
            row.login, row.token, row.method, row.scopes, row.linked_at = login, encrypted, method, scopes, now()
        self.db.audit(self.config.organization_id, principal_id, "github.linked", login=login, method=method)
        return row

    async def whoami(self, token: str) -> tuple[str, str]:
        r = await self.http.get(f"{API}/user", headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"})
        if r.status_code == 401:
            raise GitHubLinkError("GitHub didn't accept that token")
        r.raise_for_status()
        return str(r.json().get("login") or ""), r.headers.get("x-oauth-scopes", "")

    # ----- device flow ------------------------------------------------------------------------

    async def start_device_flow(self, principal_id: str, client_id: str) -> dict[str, Any]:
        r = await self.http.post(DEVICE_CODE_URL, data={"client_id": client_id, "scope": DEVICE_SCOPE},
                                 headers={"Accept": "application/json"})
        r.raise_for_status()
        data = r.json()
        if "device_code" not in data:
            raise GitHubLinkError(f"GitHub refused the device flow: {data.get('error_description') or data.get('error') or data}")
        self.db.kv_set("github_device", principal_id, {"device_code": self.box.encrypt(data["device_code"]),
                                                       "interval": data.get("interval", 5)})
        return {"user_code": data["user_code"], "verification_uri": data["verification_uri"],
                "expires_in": data.get("expires_in", 900), "interval": data.get("interval", 5)}

    async def poll_device_flow(self, principal_id: str, client_id: str) -> GitHubLink | None:
        """The link once the person has entered the code on GitHub; None while GitHub is still waiting for them."""
        pending = self.db.kv_get("github_device", principal_id)
        if not pending:
            raise GitHubLinkError("start linking first")
        r = await self.http.post(TOKEN_URL, headers={"Accept": "application/json"}, data={
            "client_id": client_id, "device_code": self.box.decrypt(pending["device_code"]),
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code"})
        r.raise_for_status()
        data = r.json()
        if data.get("error") in ("authorization_pending", "slow_down"):
            return None
        if "access_token" not in data:
            self.db.kv_set("github_device", principal_id, None)
            raise GitHubLinkError(f"GitHub didn't link the account: {data.get('error_description') or data.get('error')}")
        self.db.kv_set("github_device", principal_id, None)
        return await self.link_token(principal_id, data["access_token"], method="device")

