"""RSS/Atom feeds: WordPress.org support forums, Reddit searches, GitHub Discussions, vendor advisories."""

from __future__ import annotations

import html
import re
import xml.etree.ElementTree as ET
from typing import Any

from ..events import InboundEvent
from .base import Connector, register

_TAGS = re.compile(r"<[^>]+>")
ATOM = "{http://www.w3.org/2005/Atom}"
MAX_SEEN = 2000  # entries remembered per feed; feeds show their latest few dozen


def parse_feed(xml_text: str) -> list[dict[str, str]]:
    root = ET.fromstring(xml_text)
    items = []
    for it in root.iter("item"):
        items.append({"id": (it.findtext("guid") or it.findtext("link") or "").strip(), "title": it.findtext("title") or "",
                      "url": (it.findtext("link") or "").strip(), "author": it.findtext("{http://purl.org/dc/elements/1.1/}creator") or it.findtext("author") or "",
                      "body": it.findtext("description") or ""})
    for e in root.iter(f"{ATOM}entry"):
        link = e.find(f"{ATOM}link")
        items.append({"id": (e.findtext(f"{ATOM}id") or "").strip(), "title": e.findtext(f"{ATOM}title") or "",
                      "url": link.get("href", "") if link is not None else "", "author": e.findtext(f"{ATOM}author/{ATOM}name") or "",
                      "body": e.findtext(f"{ATOM}content") or e.findtext(f"{ATOM}summary") or ""})
    for i in items:
        i["body"] = html.unescape(_TAGS.sub(" ", i["body"])).strip()[:6000]
    return items


@register
class Feeds(Connector):
    """settings.feeds: [{url, platform, kind: community|advisory, keywords?: [..], enabled?: false}]"""

    type = "feeds"
    capabilities = frozenset({"intake"})

    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self.poll_seconds = float(self.settings.get("poll_seconds", 900))

    async def poll(self) -> list[InboundEvent]:
        events = []
        for feed in self.setting("feeds", []):
            if feed.get("enabled") is False:  # paused in Settings → Connections → Community; kept for later
                continue
            r = await self.http.get(feed["url"], follow_redirects=True)
            r.raise_for_status()
            primed = self.cursor(f"primed:{feed['url']}", False)
            # What this feed has shown before. Without it, the poll after the first one announced every old entry again.
            # A feed primed before this list existed learns what it shows now, quietly, like a first poll.
            seen_list = self.cursor(f"seen:{feed['url']}", None)
            learning = not primed or seen_list is None
            seen = set(seen_list or [])
            keywords = [k.lower() for k in feed.get("keywords", [])]
            items = parse_feed(r.text)
            for item in items:
                key = item["id"] or item["url"]
                if key in seen:
                    continue
                seen.add(key)
                seen_list = [*(seen_list or []), key]
                hay = f"{item['title']} {item['body']}".lower()
                if keywords and not any(k in hay for k in keywords):
                    continue
                if learning:
                    continue  # first poll: learn what's there, don't flood the desk
                kind = feed.get("kind", "community")
                events.append(InboundEvent(
                    event_type="community.item" if kind == "community" else "web.changed", source=self.name,
                    idempotency_key=item["id"] or item["url"],
                    payload={"platform": feed.get("platform", "feed"), "url": item["url"], "author": item["author"],
                             "title": item["title"], "body": item["body"], "label": feed.get("platform", ""),
                             "diff": f"New entry: {item['title']}\n{item['body']}", "reply_connector": feed.get("reply_connector")},
                ))
            self.save_cursor(f"seen:{feed['url']}", list(seen_list or [])[-MAX_SEEN:])
            self.save_cursor(f"primed:{feed['url']}", True)
        return events
