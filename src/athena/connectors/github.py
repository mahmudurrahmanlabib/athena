"""GitHub: engineering issues out, issue/PR/release state in."""

from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import Mapping
from typing import Any

from ..events import InboundEvent
from ..tooling import Tool, ToolContext, schema
from .base import Connector, Delivery, register

API = "https://api.github.com"


@register
class GitHub(Connector):
    type = "github"
    capabilities = frozenset({"intake", "deliver", "webhook", "tools"})

    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self.poll_seconds = float(self.settings.get("poll_seconds", 900))

    @property
    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.setting('token', required=True)}", "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28"}

    @property
    def repo(self) -> str:
        return self.setting("repo", required=True)

    async def poll(self) -> list[InboundEvent]:
        """New releases on watched repos (the repo itself plus `release_repos`)."""
        events = []
        seen = set(self.cursor("seen_releases", []) or [])
        primed = bool(self.cursor("primed", False))
        for repo in [self.repo, *self.setting("release_repos", [])]:
            r = await self.http.get(f"{API}/repos/{repo}/releases", params={"per_page": 5}, headers=self.headers)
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
        secret = self.setting("webhook_secret")
        if secret:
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
        if d.kind != "dev_issue":
            raise ValueError("GitHub only delivers engineering issues")
        repo = d.destination or self.repo
        payload = {"title": d.subject or "Support escalation", "body": d.body + f"\n\n<sub>Filed by Athena · draft {d.draft_id}</sub>",
                   "labels": d.meta.get("labels") or self.setting("labels", ["support"])}
        r = await self.http.post(f"{API}/repos/{repo}/issues", json=payload, headers=self.headers)
        r.raise_for_status()
        return r.json()["html_url"]

    def tools(self) -> list[Tool]:
        async def search_issues(i: dict[str, Any], ctx: ToolContext) -> Any:
            q = f"{i['query']} repo:{i.get('repo') or self.repo} is:issue"
            r = await self.http.get(f"{API}/search/issues", params={"q": q, "per_page": 10}, headers=self.headers)
            r.raise_for_status()
            return [{"url": x["html_url"], "title": x["title"], "state": x["state"], "updated_at": x["updated_at"],
                     "labels": [lb["name"] for lb in x.get("labels", [])]} for x in r.json().get("items", [])]

        async def get_issue(i: dict[str, Any], ctx: ToolContext) -> Any:
            r = await self.http.get(f"{API}/repos/{i.get('repo') or self.repo}/issues/{i['number']}", headers=self.headers)
            r.raise_for_status()
            x = r.json()
            comments = await self.http.get(x["comments_url"], params={"per_page": 20}, headers=self.headers)
            return {"url": x["html_url"], "title": x["title"], "state": x["state"], "assignees": [a["login"] for a in x.get("assignees", [])],
                    "body": (x.get("body") or "")[:4000],
                    "comments": [{"by": c["user"]["login"], "at": c["created_at"], "body": c["body"][:1500]} for c in comments.json()]}

        async def list_releases(i: dict[str, Any], ctx: ToolContext) -> Any:
            r = await self.http.get(f"{API}/repos/{i.get('repo') or self.repo}/releases", params={"per_page": 5}, headers=self.headers)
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
