"""Watch pages (docs, changelogs, pricing, status, advisories) and report meaningful changes."""

from __future__ import annotations

import difflib
import hashlib
import html
import re
from typing import Any

from ..events import InboundEvent
from .base import Connector, register

_DROP = re.compile(r"<(script|style|noscript|svg|nav|footer)[^>]*>.*?</\1>", re.S | re.I)
_TAGS = re.compile(r"<[^>]+>")


def page_text(raw: str, selector_regex: str | None = None) -> str:
    if selector_regex:
        m = re.search(selector_regex, raw, re.S | re.I)
        raw = m.group(1) if m and m.groups() else (m.group(0) if m else raw)
    text = html.unescape(_TAGS.sub("\n", _DROP.sub("", raw)))
    lines = [re.sub(r"\s+", " ", ln).strip() for ln in text.splitlines()]
    return "\n".join(ln for ln in lines if ln)


@register
class WebWatch(Connector):
    """settings.pages: [{url, label?, region_regex?, ignore_regex?, min_changed_chars?}]"""

    type = "webwatch"
    capabilities = frozenset({"intake"})

    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self.poll_seconds = float(self.settings.get("poll_seconds", 3600))

    async def poll(self) -> list[InboundEvent]:
        events = []
        for page in self.setting("pages", []):
            url = page["url"]
            try:
                r = await self.http.get(url, follow_redirects=True)
                r.raise_for_status()
            except Exception as e:
                self.ctx.db.audit(self.ctx.config.organization_id, self.name, "webwatch.fetch_failed", url=url, error=str(e)[:300])
                continue
            text = page_text(r.text, page.get("region_regex"))
            if page.get("ignore_regex"):
                text = re.sub(page["ignore_regex"], "", text)
            digest = hashlib.sha256(text.encode()).hexdigest()
            prev = self.cursor(url)
            self.save_cursor(url, {"hash": digest, "text": text[:200000]})
            if prev is None or prev.get("hash") == digest:
                continue
            diff = list(difflib.unified_diff(prev.get("text", "").splitlines(), text.splitlines(), lineterm="", n=1))
            changed = sum(len(ln) - 1 for ln in diff if ln[:1] in "+-" and not ln.startswith(("+++", "---")))
            if changed < int(page.get("min_changed_chars", 40)):
                continue
            events.append(InboundEvent(
                event_type="web.changed", source=self.name, idempotency_key=f"{url}:{digest}",
                payload={"url": url, "label": page.get("label", ""), "title": page.get("label") or url,
                         "diff": "\n".join(diff)[:12000], "changed_chars": changed},
            ))
        return events
