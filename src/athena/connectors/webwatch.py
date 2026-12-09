"""Watch pages (docs, changelogs, pricing, status, advisories) and report meaningful changes as `web.changed` events.

Pages come from `settings.pages` in athena.yaml and, with `features: {watched_pages: true}`, from the console's
Watched pages (the `watched_pages` table, rows whose `connector` is this one). Each page can have:
- `every_minutes`: its own schedule (default: the connector's `poll_seconds`, one hour);
- `css` (a CSS selector, see htmlselect.py) or `region_regex`: the part of the page to compare;
- `ignore_regex`: noise to drop first (dates, visitor counters); `min_changed_chars`: how much must change;
- `render_js`: fetch with a headless browser for pages that build themselves in JavaScript. Needs
  `features: {webwatch_js: true}` and Playwright installed (`pip install playwright && playwright install chromium`).
Pages added in the console are fetched with the SSRF guard: public addresses only, redirects checked too.
"""

from __future__ import annotations

import asyncio
import difflib
import hashlib
import html
import logging
import re
import time
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import urljoin, urlparse

from ..db import now
from ..events import InboundEvent
from ..htmlselect import select
from .base import Connector, register

log = logging.getLogger("athena.webwatch")
_DROP = re.compile(r"<(script|style|noscript|svg|nav|footer)[^>]*>.*?</\1>", re.S | re.I)
_TAGS = re.compile(r"<[^>]+>")
MAX_BYTES = 3_000_000
TICK_SECONDS = 60  # how often the connector looks for pages that are due


class FetchError(Exception):
    pass


class _Redirect(Exception):
    def __init__(self, location: str):
        super().__init__(location)
        self.location = location


def page_text(raw: str, selector_regex: str | None = None, css: str | None = None) -> str:
    if css:
        parts = select(raw, css)
        raw = "\n".join(parts) if parts else ""
    if selector_regex:
        m = re.search(selector_regex, raw, re.S | re.I)
        raw = m.group(1) if m and m.groups() else (m.group(0) if m else raw)
    text = html.unescape(_TAGS.sub("\n", _DROP.sub("", raw)))
    lines = [re.sub(r"\s+", " ", ln).strip() for ln in text.splitlines()]
    return "\n".join(ln for ln in lines if ln)


def guarded_route(guard: Callable[[str], Awaitable[None]]) -> Callable[[Any], Awaitable[None]]:
    """A Playwright route handler that runs the SSRF guard on every request the browser makes, redirects and
    sub-resources included, and aborts the ones it refuses."""

    async def handle(route: Any) -> None:
        try:
            await guard(route.request.url)
        except Exception:  # refused, or the name doesn't resolve: either way the browser must not wait on it
            await route.abort("blockedbyclient")
            return
        await route.continue_()

    return handle


async def render_with_browser(url: str, timeout_seconds: float = 30, *, guard: Callable[[str], Awaitable[None]] | None = None) -> str:
    """The page's HTML after its scripts ran. Imported lazily: Playwright is optional."""
    try:
        from playwright.async_api import async_playwright  # type: ignore[import-not-found]
    except ImportError:
        raise FetchError("render_js needs Playwright: pip install playwright && playwright install chromium") from None
    async with async_playwright() as p:
        browser = await p.chromium.launch()
        try:
            page = await browser.new_page()
            if guard is not None:
                await page.route("**/*", guarded_route(guard))
            await page.goto(url, wait_until="networkidle", timeout=timeout_seconds * 1000)
            return await page.content()
        finally:
            await browser.close()


@register
class WebWatch(Connector):
    """settings.pages: [{url, label?, every_minutes?, css?, region_regex?, ignore_regex?, min_changed_chars?, render_js?}]"""

    type = "webwatch"
    capabilities = frozenset({"intake"})

    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self.default_seconds = float(self.settings.get("poll_seconds", 3600))
        self.poll_seconds = min(float(TICK_SECONDS), self.default_seconds)  # each page keeps its own schedule
        self.renderer = render_with_browser  # tests swap in a fake browser

    # ----- which pages ---------------------------------------------------------------------

    def pages(self) -> list[dict[str, Any]]:
        out = [{**p, "guard": False} for p in self.setting("pages", []) or []]
        if self._db_pages_on() and self._console_mode() == "builtin":  # Watched pages → "Your own detector" or "Off"
            from ..routines import all_switched_off
            from ..watch import WatchStore

            off = all_switched_off(self.ctx.db)
            for row in WatchStore(self.ctx.db, self.ctx.config.organization_id).all(connector=self.name):
                if row.enabled and "page_watch" not in off.get(row.product_id or "", ()):
                    out.append({"id": row.id, "url": row.url, "label": row.label, "every_minutes": row.every_minutes,
                                "css": row.css, "region_regex": row.region_regex, "ignore_regex": row.ignore_regex,
                                "min_changed_chars": row.min_changed_chars, "render_js": row.render_js,
                                "product_id": row.product_id, "guard": True})
        return out

    def _db_pages_on(self) -> bool:
        try:
            return self.ctx.config.feature("watched_pages")
        except KeyError:
            return False

    def _console_mode(self) -> str:
        from ..companions import watch_mode

        return watch_mode(self.ctx.db)

    def due(self, page: dict[str, Any], now_s: float) -> bool:
        every = float(page["every_minutes"]) * 60 if page.get("every_minutes") else self.default_seconds
        last = self.cursor(f"checked:{page['url']}")
        return last is None or now_s - float(last) >= every - 1

    # ----- checking ------------------------------------------------------------------------

    async def fetch(self, page: dict[str, Any]) -> str:
        url = page["url"]
        if page.get("render_js"):
            try:
                js_on = self.ctx.config.feature("webwatch_js")
            except KeyError:
                js_on = False
            if not js_on:
                raise FetchError("render_js is off until `features: {webwatch_js: true}`")
            if page.get("guard"):
                await self._guard(url)
                return await self.renderer(url, guard=self._guard)
            return await self.renderer(url)
        if not page.get("guard"):
            return await self._read(url, follow_redirects=True)
        current = url
        for _ in range(5):  # follow redirects by hand so each hop passes the guard
            await self._guard(current)
            try:
                return await self._read(current, follow_redirects=False)
            except _Redirect as hop:
                current = urljoin(current, hop.location)
        raise FetchError("too many redirects")

    async def _read(self, url: str, *, follow_redirects: bool) -> str:
        """The page's text, streamed so a huge page is refused once it passes MAX_BYTES instead of read in full."""
        async with self.http.stream("GET", url, follow_redirects=follow_redirects) as r:
            if not follow_redirects and r.is_redirect and r.headers.get("location"):
                raise _Redirect(r.headers["location"])
            r.raise_for_status()
            body = bytearray()
            async for chunk in r.aiter_bytes():
                body += chunk
                if len(body) > MAX_BYTES:
                    raise FetchError(f"page is larger than {MAX_BYTES // 1_000_000} MB")
            return body.decode(r.encoding or "utf-8", errors="replace")

    async def _guard(self, url: str) -> None:
        from ..tools import _guard_host

        u = urlparse(url)
        if u.scheme not in ("http", "https") or not u.hostname:
            raise FetchError("only http(s) pages can be watched")
        try:
            await asyncio.to_thread(_guard_host, u.hostname, self.ctx.config.diagnostics_allow_private_targets)
        except PermissionError as e:
            raise FetchError(str(e)) from None

    async def poll(self) -> list[InboundEvent]:
        events = []
        now_s = time.time()
        for page in self.pages():
            if not self.due(page, now_s):
                continue
            url = page["url"]
            self.save_cursor(f"checked:{url}", now_s)
            try:
                raw = await self.fetch(page)
                text = page_text(raw, page.get("region_regex") or None, page.get("css") or None)
                if page.get("ignore_regex"):
                    text = re.sub(page["ignore_regex"], "", text)
            except Exception as e:  # one bad page never stops the others
                self.ctx.db.audit(self.ctx.config.organization_id, self.name, "webwatch.fetch_failed", url=url, error=str(e)[:300])
                self._mark(page, last_checked_at=now(), last_error=f"{type(e).__name__}: {e}"[:1000])
                continue
            digest = hashlib.sha256(text.encode()).hexdigest()
            prev = self.cursor(url)
            self.save_cursor(url, {"hash": digest, "text": text[:200000]})
            self._mark(page, last_checked_at=now(), last_error="")
            if prev is None or prev.get("hash") == digest:
                continue
            diff = list(difflib.unified_diff(prev.get("text", "").splitlines(), text.splitlines(), lineterm="", n=1))
            changed = sum(len(ln) - 1 for ln in diff if ln[:1] in "+-" and not ln.startswith(("+++", "---")))
            if changed < int(page.get("min_changed_chars", 40) or 0):
                continue
            self._mark(page, last_changed_at=now())
            payload = {"url": url, "label": page.get("label", ""), "title": page.get("label") or url,
                       "diff": "\n".join(diff)[:12000], "changed_chars": changed}
            if page.get("product_id"):
                payload["product_id"] = page["product_id"]
            events.append(InboundEvent(event_type="web.changed", source=self.name, idempotency_key=f"{url}:{digest}", payload=payload))
        return events

    def _mark(self, page: dict[str, Any], **fields: Any) -> None:
        if not page.get("id"):
            return
        from ..watch import WatchStore

        WatchStore(self.ctx.db, self.ctx.config.organization_id).mark(page["id"], **fields)
