"""GitHub: engineering issues out, issue/PR/release state in."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import time
from collections.abc import Mapping
from typing import Any

from ..events import InboundEvent
from ..tooling import Tool, ToolContext, schema
from .base import Connector, Delivery, register

API = "https://api.github.com"
MAX_PR_FILES = 30  # files in one draft pull request
DOC_SUFFIXES = (".md", ".mdx", ".markdown")  # what a draft pull request may write (docsgap._SAFE_PATH allows the same)
_ISSUE_URL = re.compile(r"^https://github\.com/([\w.-]+)/([\w.-]+)/(?:issues|pull)/(\d+)/?(?:#.*)?$")
log = logging.getLogger("athena.github")


def parse_issue_url(url: str) -> tuple[str, int] | None:
    """("owner/repo", number) for a github.com issue or PR URL."""
    m = _ISSUE_URL.match((url or "").strip())
    return (f"{m.group(1)}/{m.group(2)}", int(m.group(3))) if m else None


@register
class GitHub(Connector):
    type = "github"
    capabilities = frozenset({"intake", "deliver", "webhook", "tools"})

    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self.poll_seconds = float(self.settings.get("poll_seconds", 900))
        self._installation: tuple[str, float] | None = None  # (token, expires at, monotonic)
        self.links: Any = None  # athena.github_links.GitHubLinks, bound by the runtime (PRD R12, "File as me")

    @property
    def headers(self) -> dict[str, str]:
        """Static token headers (the `token` setting). Prefer `await auth_headers()`, which also handles GitHub App auth."""
        return {"Authorization": f"Bearer {self.setting('token', required=True)}", "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28"}

    @property
    def uses_app(self) -> bool:
        return bool(self.setting("app_id") and self.setting("private_key") and self.setting("installation_id"))

    async def auth_headers(self, user_token: str | None = None) -> dict[str, str]:
        """A person's own token when given; else the GitHub App installation token; else the `token` setting."""
        base = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
        if user_token:
            return {**base, "Authorization": f"Bearer {user_token}"}
        if self.uses_app:
            return {**base, "Authorization": f"Bearer {await self._installation_token()}"}
        return {**base, "Authorization": f"Bearer {self.setting('token', required=True)}"}

    async def _installation_token(self) -> str:
        """GitHub App auth: a short-lived JWT signed with the app's key buys an installation token (cached ~1 hour)."""
        if self._installation and self._installation[1] > time.monotonic() + 120:
            return self._installation[0]
        try:
            import jwt
        except ImportError as e:
            raise RuntimeError("GitHub App auth needs PyJWT with cryptography: pip install 'pyjwt[crypto]'") from e
        issued = int(time.time())
        assertion = jwt.encode({"iat": issued - 60, "exp": issued + 540, "iss": str(self.setting("app_id"))},
                               str(self.setting("private_key")), algorithm="RS256")
        r = await self.http.post(f"{API}/app/installations/{self.setting('installation_id')}/access_tokens",
                                 headers={"Authorization": f"Bearer {assertion}", "Accept": "application/vnd.github+json"})
        r.raise_for_status()
        token = r.json()["token"]
        self._installation = (token, time.monotonic() + 3300)  # GitHub's are valid for an hour
        return token

    @property
    def repo(self) -> str:
        return self.setting("repo", required=True)

    async def poll(self) -> list[InboundEvent]:
        """New releases on watched repos (the repo itself plus `release_repos`)."""
        events = []
        seen = set(self.cursor("seen_releases", []) or [])
        primed = bool(self.cursor("primed", False))
        for repo in [self.repo, *self.setting("release_repos", [])]:
            r = await self.http.get(f"{API}/repos/{repo}/releases", params={"per_page": 5}, headers=await self.auth_headers())
            if r.status_code == 404:
                continue
            r.raise_for_status()
            for rel in r.json():
                if rel.get("draft") or rel["id"] in seen:
                    continue
                seen.add(rel["id"])
                if primed:  # the first poll only learns what already exists
                    events.append(self._release_event(repo, rel))
        self.save_cursor("seen_releases", sorted(seen)[-200:])
        self.save_cursor("primed", True)
        return events

    def _release_event(self, repo: str, rel: dict[str, Any]) -> InboundEvent:
        return InboundEvent(
            event_type="release.published", source=self.name, idempotency_key=f"release:{rel['id']}",
            payload={"repo": repo, "tag": rel.get("tag_name"), "name": rel.get("name"), "body": rel.get("body") or "",
                     "url": rel.get("html_url"), "product": self.setting("products", {}).get(repo)},
        )

    async def handle_webhook(self, body: bytes, headers: Mapping[str, str]) -> list[InboundEvent]:
        secret = self.webhook_secret()
        expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, headers.get("x-hub-signature-256", "")):
            raise PermissionError("bad GitHub signature")
        kind, data = headers.get("x-github-event", ""), json.loads(body or b"{}")
        delivery = headers.get("x-github-delivery", "")
        if kind == "release" and data.get("action") == "published":
            return [self._release_event(data["repository"]["full_name"], data["release"])]
        if kind == "issues" and data.get("action") in ("closed", "reopened"):
            issue = data["issue"]
            return [InboundEvent(event_type="dev.issue.updated", source=self.name, idempotency_key=f"issue:{delivery}",
                                 payload={"url": issue["html_url"], "state": "closed" if data["action"] == "closed" else "open",
                                          "title": issue.get("title")})]
        if kind == "pull_request" and data.get("action") == "closed" and data["pull_request"].get("merged"):
            pr = data["pull_request"]
            urls = _linked_issue_urls(pr.get("body") or "", data["repository"]["html_url"])
            return [InboundEvent(event_type="dev.issue.updated", source=self.name, idempotency_key=f"pr:{delivery}:{u}",
                                 payload={"url": u, "state": "merged", "title": pr.get("title")}) for u in urls]
        return []

    async def deliver(self, d: Delivery) -> str:
        if d.kind == "dev_issue_comment":
            return await self._comment(d)
        if d.kind != "dev_issue":
            raise ValueError("GitHub only delivers engineering issues and issue comments")
        repo = d.destination or self.repo
        headers, footer = await self._filer(d)
        payload: dict[str, Any] = {"title": d.subject or "Support escalation", "body": d.body + footer,
                                   "labels": d.meta.get("labels") or self.setting("labels", ["support"])}
        if d.meta.get("assignees"):
            payload["assignees"] = d.meta["assignees"]
        r = await self.http.post(f"{API}/repos/{repo}/issues", json=payload, headers=headers)
        if r.status_code == 422 and "assignees" in payload:  # an assignee who can't be assigned in that repo
            payload.pop("assignees")
            r = await self.http.post(f"{API}/repos/{repo}/issues", json=payload, headers=headers)
        r.raise_for_status()
        return r.json()["html_url"]

    async def _comment(self, d: Delivery) -> str:
        target = parse_issue_url(d.destination or "")
        if target is None:
            raise ValueError(f"not a GitHub issue URL: {d.destination}")
        headers, footer = await self._filer(d)
        r = await self.http.post(f"{API}/repos/{target[0]}/issues/{target[1]}/comments", json={"body": d.body + footer}, headers=headers)
        r.raise_for_status()
        return r.json().get("html_url") or d.destination or ""

    async def _filer(self, d: Delivery) -> tuple[dict[str, str], str]:
        """Who files it: the approver ("File as me", their linked token) or Athena. No linked token falls back, loudly."""
        who = str((d.action or {}).get("file_as") or "athena")
        if who.startswith("user:"):
            pid = who.split(":", 1)[1]
            token = self.links.token_for(pid) if self.links is not None else None
            if token:
                return await self.auth_headers(token), f"\n\n<sub>Filed with Athena · draft {d.draft_id}</sub>"
            if self.ctx.dispatcher is not None:
                await self.ctx.dispatcher.notify_team(
                    f"{pid} chose File as me, but has no linked GitHub account, so Athena filed it under her own name. "
                    f"Link yours at {self.ctx.config.web.public_url.rstrip('/')}/github.", kind="notice")
            return await self.auth_headers(), f"\n\n<sub>Filed by Athena for {pid} · draft {d.draft_id}</sub>"
        return await self.auth_headers(), f"\n\n<sub>Filed by Athena · draft {d.draft_id}</sub>"

    async def open_draft_pr(self, repo: str, *, path: str, content: str, title: str, body: str, branch: str) -> str:
        """Commit one file to a new branch and open a DRAFT pull request. Athena never merges: a person reviews it."""
        return await self.open_draft_pr_files(repo, files={path: content}, title=title, body=body, branch=branch)

    async def open_draft_pr_files(self, repo: str, *, files: dict[str, str], title: str, body: str, branch: str) -> str:
        """Commit several files to a new branch and open ONE draft pull request. Athena never merges: a person reviews it.
        Only documents, only relative paths: nothing here can touch the default branch, code, or a file outside the docs."""
        import base64

        if not files:
            raise ValueError("no files to commit")
        if len(files) > MAX_PR_FILES:
            raise ValueError(f"at most {MAX_PR_FILES} files in one pull request")
        for path in files:
            if path.startswith("/") or ".." in path or "\\" in path or not path.lower().endswith(DOC_SUFFIXES):
                raise ValueError(f"refusing to write {path!r}: only relative Markdown paths inside the repository")
        headers = await self.auth_headers()
        r = await self.http.get(f"{API}/repos/{repo}", headers=headers)
        r.raise_for_status()
        base = r.json()["default_branch"]
        r = await self.http.get(f"{API}/repos/{repo}/git/ref/heads/{base}", headers=headers)
        r.raise_for_status()
        r = await self.http.post(f"{API}/repos/{repo}/git/refs", json={"ref": f"refs/heads/{branch}", "sha": r.json()["object"]["sha"]},
                                 headers=headers)
        r.raise_for_status()
        for path, content in files.items():
            existing = await self.http.get(f"{API}/repos/{repo}/contents/{path}", params={"ref": branch}, headers=headers)
            put: dict[str, Any] = {"message": title, "branch": branch, "content": base64.b64encode(content.encode()).decode()}
            if existing.status_code == 200 and isinstance(existing.json(), dict) and existing.json().get("sha"):
                put["sha"] = existing.json()["sha"]
            r = await self.http.put(f"{API}/repos/{repo}/contents/{path}", json=put, headers=headers)
            r.raise_for_status()
        r = await self.http.post(f"{API}/repos/{repo}/pulls", json={"title": title, "head": branch, "base": base, "body": body,
                                                                   "draft": True}, headers=headers)
        r.raise_for_status()
        return r.json()["html_url"]

    async def pull_linked_issues(self, repo: str, number: int) -> list[str]:
        """The issues a pull request says it fixes ("fixes #12")."""
        r = await self.http.get(f"{API}/repos/{repo}/pulls/{number}", headers=await self.auth_headers())
        if r.status_code != 200:
            return []
        return _linked_issue_urls(r.json().get("body") or "", f"https://github.com/{repo}")

    async def search(self, query: str, repo: str | None = None, limit: int = 5) -> list[dict[str, Any]]:
        """Possible duplicates: open and closed issues matching the words."""
        q = f"{query} repo:{repo or self.repo} is:issue"
        r = await self.http.get(f"{API}/search/issues", params={"q": q, "per_page": limit}, headers=await self.auth_headers())
        r.raise_for_status()
        return [{"url": x["html_url"], "title": x["title"], "state": x["state"], "updated_at": x["updated_at"]}
                for x in r.json().get("items", [])[:limit]]

    def tools(self) -> list[Tool]:
        async def search_issues(i: dict[str, Any], ctx: ToolContext) -> Any:
            q = f"{i['query']} repo:{i.get('repo') or self.repo} is:issue"
            r = await self.http.get(f"{API}/search/issues", params={"q": q, "per_page": 10}, headers=await self.auth_headers())
            r.raise_for_status()
            return [{"url": x["html_url"], "title": x["title"], "state": x["state"], "updated_at": x["updated_at"],
                     "labels": [lb["name"] for lb in x.get("labels", [])]} for x in r.json().get("items", [])]

        async def get_issue(i: dict[str, Any], ctx: ToolContext) -> Any:
            headers = await self.auth_headers()
            r = await self.http.get(f"{API}/repos/{i.get('repo') or self.repo}/issues/{i['number']}", headers=headers)
            r.raise_for_status()
            x = r.json()
            comments = await self.http.get(x["comments_url"], params={"per_page": 20}, headers=headers)
            return {"url": x["html_url"], "title": x["title"], "state": x["state"], "assignees": [a["login"] for a in x.get("assignees", [])],
                    "body": (x.get("body") or "")[:4000],
                    "comments": [{"by": c["user"]["login"], "at": c["created_at"], "body": c["body"][:1500]} for c in comments.json()]}

        async def list_releases(i: dict[str, Any], ctx: ToolContext) -> Any:
            r = await self.http.get(f"{API}/repos/{i.get('repo') or self.repo}/releases", params={"per_page": 5},
                                    headers=await self.auth_headers())
            r.raise_for_status()
            return [{"tag": x["tag_name"], "name": x.get("name"), "published_at": x.get("published_at"),
                     "url": x["html_url"], "notes": (x.get("body") or "")[:2500]} for x in r.json()]

        S = {"type": "string"}
        return [
            Tool(f"{self.name}_search_issues", "Search engineering issues before escalating (find duplicates).",
                 schema({"query": S, "repo": S}, ["query"]), search_issues, 0, "search"),
            Tool(f"{self.name}_get_issue", "Read an engineering issue with its latest comments.",
                 schema({"number": {"type": "integer"}, "repo": S}, ["number"]), get_issue, 0, "read"),
            Tool(f"{self.name}_list_releases", "Recent releases with notes (what changed, what was fixed).",
                 schema({"repo": S}), list_releases, 0, "read"),
        ]


def _linked_issue_urls(body: str, repo_url: str) -> list[str]:
    import re

    nums = re.findall(r"(?i)\b(?:fix(?:es|ed)?|close[sd]?|resolve[sd]?)\s+#(\d+)", body)
    return [f"{repo_url}/issues/{n}" for n in dict.fromkeys(nums)]
