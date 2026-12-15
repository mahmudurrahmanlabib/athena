"""A polite, SSRF-guarded crawler that turns a product's public pages into clean markdown (PRD R6).

Sitemap first, then same-site links. It obeys robots.txt (including Crawl-delay and meta robots), caps pages and rate
per source, refuses private and loopback hosts on every request and redirect, and never leaves the site it started on.
Everything it returns is untrusted page text: it becomes knowledge, never instructions.
"""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import html
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urldefrag, urljoin, urlparse
from urllib.robotparser import RobotFileParser

import httpx

log = logging.getLogger("athena.crawl")

USER_AGENT = "Athena-Support"
_SKIP_EXT = re.compile(r"\.(png|jpe?g|gif|svg|webp|ico|bmp|pdf|zip|gz|tgz|rar|7z|dmg|exe|css|js|mjs|json|xml|rss|atom|txt|csv|"
                       r"woff2?|ttf|eot|mp3|mp4|webm|mov|avi)$", re.I)
_LOC = re.compile(r"<loc>\s*([^<\s]+)\s*</loc>", re.I)
HTML_TYPES = ("text/html", "application/xhtml+xml")
TEXT_TYPES = ("text/plain", "text/markdown")

Guard = Callable[[str], Awaitable[None]]
Progress = Callable[[str, dict[str, Any]], None]


class CrawlError(Exception):
    pass


@dataclass
class CrawlLimits:
    page_cap: int = 200  # pages stored per crawl
    delay_seconds: float = 1.0  # between requests to the site; robots.txt Crawl-delay raises it (up to max_delay_seconds)
    max_delay_seconds: float = 30.0
    max_bytes: int = 2_000_000  # per response
    max_redirects: int = 5
    max_sitemaps: int = 20
    allow_query: bool = False  # follow links with ?query strings (off: they tend to be endless)


@dataclass
class Page:
    url: str
    title: str
    markdown: str

    @property
    def content_hash(self) -> str:
        return hashlib.sha256(self.markdown.encode()).hexdigest()


@dataclass
class CrawlResult:
    pages: list[Page] = field(default_factory=list)
    skipped: dict[str, str] = field(default_factory=dict)  # url -> why
    capped: bool = False  # stopped at page_cap, so pages not seen may still exist
    # Pages skipped for a reason that may pass (a timeout, a dropped connection, HTTP 429 or 5xx). Pages not seen may
    # still exist, so the crawl doesn't count as complete.
    transient: int = 0


@dataclass
class _Fetched:
    url: str  # after redirects
    status: int
    content_type: str
    body: bytes


async def public_host_guard(host: str, allow_private: bool = False) -> None:
    """The diagnostics SSRF guard (tools._guard_host): every address the host resolves to must be public."""
    from .tools import _guard_host

    await asyncio.to_thread(_guard_host, host, allow_private)


def same_site(a: str, b: str) -> bool:
    """One site: same scheme-less host (www. ignored) and port."""
    pa, pb = urlparse(a), urlparse(b)

    def key(p: Any) -> tuple[str, int | None]:
        host = (p.hostname or "").lower()
        return (host[4:] if host.startswith("www.") else host, p.port)

    return key(pa) == key(pb)


def normalize(url: str, base: str | None = None) -> str | None:
    """Absolute http(s) URL without its fragment, or None for mailto:, javascript:, and the like."""
    url = urljoin(base, url.strip()) if base else url.strip()
    url, _ = urldefrag(url)
    p = urlparse(url)
    if p.scheme not in ("http", "https") or not p.hostname:
        return None
    path = p.path or "/"
    return p._replace(path=path, netloc=p.netloc.lower()).geturl()


class Crawler:
    def __init__(self, *, client: httpx.AsyncClient | None = None, guard: Guard | None = None,
                 limits: CrawlLimits | None = None, sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
                 allow_private: bool = False, user_agent: str = USER_AGENT):
        self._client = client
        self._own_client = client is None
        self.guard = guard or (lambda host: public_host_guard(host, allow_private))
        self.limits = limits or CrawlLimits()
        self.sleep = sleep
        self.user_agent = user_agent
        self._requests = 0
        self._delay = self.limits.delay_seconds

    @property
    def client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=20.0, follow_redirects=False, headers={"User-Agent": f"{self.user_agent}/0.2"})
        return self._client

    async def aclose(self) -> None:
        if self._own_client and self._client is not None:
            await self._client.aclose()
            self._client = None

    # ----- the crawl ------------------------------------------------------------------

    async def crawl(self, start_url: str, *, path_prefix: str | None = None, on_event: Progress | None = None) -> CrawlResult:
        """Pages under start_url's site (and path_prefix, default: start_url's directory), sitemap URLs first.

        `on_event(kind, data)` hears what happens as it happens (the learning page shows it): "sitemap" {found, cap},
        "page" {url, title, read}, "skip" {url, why}. A failing listener never stops the crawl."""

        def emit(kind: str, **data: Any) -> None:
            if on_event is not None:
                try:
                    on_event(kind, data)
                except Exception:  # noqa: BLE001  (progress is a nicety)
                    log.debug("crawl progress listener failed", exc_info=True)

        start = normalize(start_url)
        if start is None:
            raise CrawlError(f"not an http(s) URL: {start_url}")
        prefix = path_prefix if path_prefix is not None else _directory(urlparse(start).path)
        robots = await self._robots(start)
        result = CrawlResult()
        queue: list[str] = [start]
        seen: set[str] = {start}

        def consider(url: str | None) -> None:
            if url is None or url in seen:
                return
            seen.add(url)
            p = urlparse(url)
            if not same_site(url, start) or not p.path.startswith(prefix) or _SKIP_EXT.search(p.path):
                return
            if p.query and not self.limits.allow_query:
                return
            queue.append(url)

        sitemap = await self._sitemap_urls(start, robots)
        for url in sitemap:
            consider(url)
        emit("sitemap", found=len(sitemap), queued=len(queue), cap=self.limits.page_cap)

        while queue and len(result.pages) < self.limits.page_cap:
            url = queue.pop(0)
            if robots is not None and not robots.can_fetch(self.user_agent, url):
                result.skipped[url] = "robots.txt"
                emit("skip", url=url, why="robots.txt")
                continue
            try:
                got = await self._get(url, origin=start)
            except CrawlError as e:
                result.skipped[url] = str(e)
                if isinstance(e.__cause__, (httpx.HTTPError, OSError)):  # not a refusal or an off-site redirect
                    result.transient += 1
                emit("skip", url=url, why=str(e))
                continue
            if got.status != 200:
                result.skipped[url] = f"HTTP {got.status}"
                if got.status == 429 or got.status >= 500:
                    result.transient += 1
                emit("skip", url=url, why=f"HTTP {got.status}")
                continue
            if got.url != url:
                seen.add(got.url)
            page, links, follow, why = self._parse(got)
            if page is None:
                result.skipped[url] = why
                emit("skip", url=url, why=why)
            else:
                result.pages.append(page)
                emit("page", url=page.url, title=page.title, read=len(result.pages), queued=len(queue), markdown=page.markdown)
            if follow:
                for link in links:
                    consider(link)
        result.capped = bool(queue) and len(result.pages) >= self.limits.page_cap
        return result

    async def fetch(self, url: str) -> _Fetched:
        """One GET of any URL (a logo, a brand page), with the SSRF guard on every hop and no redirect off its site."""
        start = normalize(url)
        if start is None:
            raise CrawlError(f"not an http(s) URL: {url}")
        return await self._get(start, origin=start)

    async def fetch_page(self, url: str) -> Page | None:
        """One page, re-fetched on its own (a web.changed event for a docs URL). Robots and the guard still apply."""
        start = normalize(url)
        if start is None:
            raise CrawlError(f"not an http(s) URL: {url}")
        robots = await self._robots(start)
        if robots is not None and not robots.can_fetch(self.user_agent, start):
            raise CrawlError("robots.txt disallows it")
        got = await self._get(start, origin=start)
        if got.status != 200:
            raise CrawlError(f"HTTP {got.status}")
        page, _, _, _ = self._parse(got)
        return page

    # ----- robots and sitemaps -----------------------------------------------------------

    async def _robots(self, start: str) -> RobotFileParser | None:
        """None means no robots.txt (everything allowed). RFC 9309: a 4xx allows all; a 5xx or no answer disallows all."""
        p = urlparse(start)
        url = f"{p.scheme}://{p.netloc}/robots.txt"
        rp = RobotFileParser(url)
        try:
            got = await self._get(url, origin=start)
        except CrawlError as e:
            if str(e).startswith(("refused", "can't resolve")):
                raise
            got = None  # unreachable: RFC 9309 says assume everything is disallowed
        if got is None or got.status >= 500:
            rp.disallow_all = True
            return rp
        if got.status >= 400:
            return None
        rp.parse(got.body.decode("utf-8", "replace").splitlines())
        delay = rp.crawl_delay(self.user_agent)
        if delay:
            self._delay = min(max(self._delay, float(delay)), self.limits.max_delay_seconds)
        return rp

    async def _sitemap_urls(self, start: str, robots: RobotFileParser | None) -> list[str]:
        p = urlparse(start)
        todo = list((robots.site_maps() if robots is not None else None) or [f"{p.scheme}://{p.netloc}/sitemap.xml"])
        found: list[str] = []
        done: set[str] = set()
        while todo and len(done) < self.limits.max_sitemaps:
            sm = normalize(todo.pop(0))
            if sm is None or sm in done or not same_site(sm, start):
                continue
            done.add(sm)
            try:
                got = await self._get(sm, origin=start)
            except CrawlError:
                continue
            if got.status != 200:
                continue
            body = got.body
            if body[:2] == b"\x1f\x8b":
                try:
                    body = gzip.decompress(body)[: self.limits.max_bytes]
                except OSError:
                    continue
            text = body.decode("utf-8", "replace")
            locs = [html.unescape(m) for m in _LOC.findall(text)]
            if "<sitemapindex" in text[:2000].lower():
                todo.extend(locs)
            else:
                found.extend(u for u in (normalize(x) for x in locs) if u)
        return found

    # ----- fetching ---------------------------------------------------------------------

    async def _get(self, url: str, *, origin: str) -> _Fetched:
        """GET with the guard on every hop. Redirects that leave the site are refused, not followed."""
        current = url
        for _ in range(self.limits.max_redirects + 1):
            host = urlparse(current).hostname or ""
            try:
                await self.guard(host)
            except PermissionError as e:
                raise CrawlError(f"refused: {e}") from e
            except OSError as e:
                raise CrawlError(f"can't resolve {host}: {e}") from e
            if self._requests:
                await self.sleep(self._delay)
            self._requests += 1
            try:
                async with self.client.stream("GET", current, headers={"User-Agent": f"{self.user_agent}/0.2"},
                                              follow_redirects=False) as r:
                    if r.is_redirect and r.headers.get("location"):
                        nxt = normalize(r.headers["location"], current)
                        if nxt is None or not same_site(nxt, origin):
                            raise CrawlError(f"redirects off the site to {r.headers['location'][:200]}")
                        current = nxt
                        continue
                    body = bytearray()
                    async for chunk in r.aiter_bytes():
                        body += chunk
                        if len(body) > self.limits.max_bytes:
                            break
                    ctype = r.headers.get("content-type", "").split(";")[0].strip().lower()
                    return _Fetched(url=current, status=r.status_code, content_type=ctype, body=bytes(body[: self.limits.max_bytes]))
            except httpx.HTTPError as e:
                raise CrawlError(f"{type(e).__name__}: {e}"[:300]) from e
        raise CrawlError("too many redirects")

    def _parse(self, got: _Fetched) -> tuple[Page | None, list[str], bool, str]:
        """(page or None, links on it, whether to follow them, why there's no page)."""
        text = got.body.decode("utf-8", "replace")
        if got.content_type in TEXT_TYPES:
            title = next((ln.lstrip("# ").strip() for ln in text.splitlines() if ln.strip()), got.url)[:300]
            return Page(got.url, title, text.strip()), [], False, ""
        if got.content_type and got.content_type not in HTML_TYPES:
            return None, [], False, f"not a page ({got.content_type})"
        doc = html_to_markdown(text, base_url=got.url)
        links = [u for u in (normalize(h, got.url) for h in doc.links) if u]
        follow = "nofollow" not in doc.robots and "none" not in doc.robots
        if "noindex" in doc.robots or "none" in doc.robots:
            return None, links, follow, "noindex"
        if not doc.markdown:
            return None, links, follow, "no content"
        return Page(got.url, doc.title or got.url, doc.markdown), links, follow, ""


def _directory(path: str) -> str:
    if not path or path == "/":
        return "/"
    return path if path.endswith("/") else path.rsplit("/", 1)[0] + "/"


# ----- HTML to markdown ------------------------------------------------------------------

_VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
_DROP = {"script", "style", "noscript", "svg", "template", "iframe", "form", "button", "select", "textarea", "canvas", "object", "dialog"}
_CHROME = {"nav", "footer", "aside"}  # site chrome; <header> too, unless it's inside the main content
_CHROME_ROLES = {"navigation", "banner", "contentinfo", "complementary", "search", "menu", "menubar", "dialog", "alert"}
_CHROME_CLASS = re.compile(r"(?:^|[\s_-])(nav|navbar|navigation|menu|footer|sidebar|breadcrumbs?|cookies?|consent|skip-link|"
                           r"site-header|share|social|newsletter|related|pagination|toc)(?:$|[\s_-])", re.I)
_BLOCK = {"p", "div", "section", "article", "main", "header", "table", "ul", "ol", "dl", "blockquote", "figure", "figcaption",
          "details", "summary", "dt", "dd"}
_MAIN_MARK = re.compile(r"<main[\s>]|role=[\"']main[\"']|<article[\s>]", re.I)


@dataclass
class Document:
    title: str
    markdown: str
    links: list[str]
    robots: str  # the meta robots content, lowercased ("" when absent)


def html_to_markdown(raw: str, *, base_url: str = "") -> Document:
    """Clean markdown of a page's main content: headings, paragraphs, lists, code, tables, and links. Chrome is dropped."""
    parser = _MarkdownParser(base_url, main_only=bool(_MAIN_MARK.search(raw)))
    try:
        parser.feed(raw)
        parser.close()
    except Exception:  # noqa: BLE001  (html.parser rarely raises; keep what was parsed)
        log.debug("html parse error on %s", base_url, exc_info=True)
    return Document(title=parser.title(), markdown=_tidy("".join(parser.out)), links=parser.links, robots=parser.robots)


class _MarkdownParser(HTMLParser):
    def __init__(self, base_url: str, *, main_only: bool):
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.main_only = main_only
        self.out: list[str] = []
        self.links: list[str] = []
        self.robots = ""
        self._title: list[str] = []
        self._h1: list[str] = []
        self._stack: list[tuple[str, bool, bool]] = []  # (tag, opened a skipped region, opened the main content)
        self._skip = 0  # inside a dropped or chrome element
        self._main = 0  # inside <main>/<article>/role=main
        self._in_title = False
        self._in_h1 = False
        self._pre = 0
        self._lists: list[str] = []  # ul | ol
        self._ol_counts: list[int] = []
        self._href: str | None = None
        self._link_text: list[str] = []
        self._row: list[str] = []  # cell tags (td/th) in the current table row
        self._tables: list[bool] = []  # per open table: header separator written yet

    # -- helpers --
    def _emitting(self) -> bool:
        return not self._skip and (self._main > 0 or not self.main_only)

    def _emit(self, text: str) -> None:
        if self._href is not None:
            self._link_text.append(text)
        elif self._emitting():
            self.out.append(text)

    def title(self) -> str:
        h1 = re.sub(r"\s+", " ", "".join(self._h1)).strip()
        t = re.sub(r"\s+", " ", "".join(self._title)).strip()
        return (h1 or t)[:300]

    # -- tags --
    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {k.lower(): (v or "") for k, v in attrs}
        if tag == "meta" and a.get("name", "").lower() == "robots":
            self.robots = a.get("content", "").lower()
        if tag == "a" and a.get("href"):
            self.links.append(a["href"])  # nav and footer links still lead to pages, even though their text is dropped
        if tag == "title":
            self._in_title = True
        if tag in _VOID:
            if tag == "br":
                self._emit("\n")
            elif tag == "hr" and self._emitting():
                self.out.append("\n\n---\n\n")
            return
        is_main = tag in ("main", "article") or a.get("role", "").lower() == "main"
        chrome = (tag in _DROP or tag in _CHROME or (tag == "header" and not self._main)
                  or a.get("role", "").lower() in _CHROME_ROLES or a.get("aria-hidden") == "true" or "hidden" in a
                  or (not is_main and bool(_CHROME_CLASS.search(f"{a.get('class', '')} {a.get('id', '')}"))))
        self._stack.append((tag, chrome, is_main and not chrome))
        if chrome:
            self._skip += 1
            return
        if is_main:
            self._main += 1
        if self._skip:
            return
        if tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            if tag == "h1":
                self._in_h1 = True
            self._emit("\n\n" + "#" * int(tag[1]) + " ")
        elif tag == "pre":
            self._pre += 1
            self._emit("\n\n```\n")
        elif tag == "code" and not self._pre:
            self._emit("`")
        elif tag in ("strong", "b"):
            self._emit("**")
        elif tag in ("em", "i"):
            self._emit("_")
        elif tag in ("ul", "ol"):
            if not self._lists:
                self._emit("\n\n")
            self._lists.append(tag)
            self._ol_counts.append(0)
        elif tag == "li":
            indent = "  " * max(0, len(self._lists) - 1)
            if self._lists and self._lists[-1] == "ol":
                self._ol_counts[-1] += 1
                self._emit(f"\n{indent}{self._ol_counts[-1]}. ")
            else:
                self._emit(f"\n{indent}- ")
        elif tag == "table":
            self._tables.append(False)
            self._emit("\n\n")
        elif tag == "tr":
            self._row = []
            self._emit("\n")
        elif tag in ("td", "th"):
            self._row.append(tag)
            self._emit("| ")
        elif tag == "blockquote":
            self._emit("\n\n> ")
        elif tag == "a" and a.get("href"):
            if self._href is None and self._emitting():
                self._href, self._link_text = a["href"], []
        elif tag in _BLOCK:
            self._emit("\n\n")

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self._in_title = False
        if tag in _VOID or not any(t == tag for t, _, _ in self._stack):
            return
        while self._stack:
            t, chrome, main = self._stack.pop()
            self._close(t, chrome, main)
            if t == tag:
                break

    def _close(self, tag: str, chrome: bool, main: bool) -> None:
        if chrome:
            self._skip -= 1
            return
        if main:
            self._main -= 1
        if self._skip:
            return
        if tag == "h1":
            self._in_h1 = False
        if tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            self._emit("\n\n")
        elif tag == "pre":
            self._pre = max(0, self._pre - 1)
            self._emit("\n```\n\n")
        elif tag == "code" and not self._pre:
            self._emit("`")
        elif tag in ("strong", "b"):
            self._emit("**")
        elif tag in ("em", "i"):
            self._emit("_")
        elif tag in ("ul", "ol"):
            if self._lists:
                self._lists.pop()
                self._ol_counts.pop()
            if not self._lists:
                self._emit("\n\n")
        elif tag == "a" and self._href is not None:
            href, text = self._href, re.sub(r"\s+", " ", "".join(self._link_text)).strip()
            self._href, self._link_text = None, []
            url = normalize(href, self.base_url) if self.base_url else href
            if text:
                self._emit(f"[{text}]({url})" if url and not href.startswith("#") and not self._pre else text)
        elif tag in ("td", "th"):
            self._emit(" ")
        elif tag == "tr":
            self._emit("|")
            if self._tables and not self._tables[-1] and self._row:
                self._tables[-1] = True  # markdown wants a separator under the first row
                self._emit("\n" + "|---" * len(self._row) + "|")
        elif tag == "table":
            if self._tables:
                self._tables.pop()
            self._emit("\n\n")
        elif tag in _BLOCK:
            self._emit("\n\n")

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self._title.append(data)
            return
        if self._in_h1 and not self._skip:
            self._h1.append(data)
        if self._pre:
            self._emit(data)
        else:
            self._emit(re.sub(r"\s+", " ", data))


def _tidy(md: str) -> str:
    lines: list[str] = []
    in_code = False
    for line in md.split("\n"):
        if line.strip().startswith("```"):
            if in_code:
                while lines and not lines[-1].strip():
                    lines.pop()  # no blank lines before a closing fence
            in_code = not in_code
            lines.append(line.strip())
            continue
        if in_code:
            lines.append(line)
            continue
        m = re.match(r"[ \t]*", line)
        indent = m.group(0) if m and re.match(r"[ \t]*(?:[-*] |\d+\. )", line) else ""
        lines.append(indent + re.sub(r"[ \t]+", " ", line.strip()))
    text = "\n".join(lines)
    text = re.sub(r"\n{3,}", "\n\n", text)
    text = re.sub(r"(?m)^(#{1,6}) +", r"\1 ", text)
    text = re.sub(r"(?m)^#{1,6}\s*$\n?", "", text)  # headings left empty
    text = re.sub(r"\*\*\s*\*\*", "", text)
    return text.strip()
