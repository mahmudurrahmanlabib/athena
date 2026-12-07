"""The product crawler: sitemap first, robots.txt, page caps, rate limits, the SSRF guard, and HTML to markdown."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from athena.crawl import Crawler, CrawlError, CrawlLimits, html_to_markdown, same_site

PAGE = "<html><head><title>{t}</title></head><body><nav><a href='/docs/nav-only'>Nav</a></nav><main><h1>{t}</h1><p>{body}</p>{links}</main>" \
       "<footer>Footer text</footer></body></html>"


def page(title: str, body: str = "Some text.", links: tuple[str, ...] = ()) -> tuple[int, str, dict[str, str]]:
    return 200, PAGE.format(t=title, body=body, links="".join(f"<a href='{u}'>{u}</a>" for u in links)), {"content-type": "text/html"}


class Site:
    """A fake web: url -> (status, body, headers). Records every request."""

    def __init__(self, routes: dict[str, tuple[int, str, dict[str, str]]]):
        self.routes = routes
        self.requested: list[str] = []
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(self.handle))

    def handle(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.requested.append(url)
        status, body, headers = self.routes.get(url, (404, "not found", {"content-type": "text/plain"}))
        return httpx.Response(status, headers=headers, content=body.encode())


async def ok_guard(host: str) -> None:
    if host in ("intranet.local", "169.254.169.254"):
        raise PermissionError(f"{host} resolves to non-public address 10.0.0.1")


def crawler(site: Site, **limits: Any) -> tuple[Crawler, list[float]]:
    sleeps: list[float] = []

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)

    return Crawler(client=site.client, guard=ok_guard, limits=CrawlLimits(**{"delay_seconds": 0.0, **limits}), sleep=sleep), sleeps


BASE = "https://docs.example.com"


async def test_sitemap_first_then_same_site_links_and_robots():
    site = Site({
        f"{BASE}/robots.txt": (200, f"User-agent: *\nDisallow: /docs/private/\nSitemap: {BASE}/sitemap.xml\n", {"content-type": "text/plain"}),
        f"{BASE}/sitemap.xml": (200, f"<urlset><url><loc>{BASE}/docs/a</loc></url><url><loc>{BASE}/docs/b</loc></url>"
                                     f"<url><loc>{BASE}/blog/x</loc></url></urlset>", {"content-type": "application/xml"}),
        f"{BASE}/docs/": page("Home", links=("/docs/c", "/docs/private/secret", "https://other.example.org/docs/z", "/docs/logo.png",
                                             "mailto:help@example.com", "/docs/c#section", "/docs/search?q=1")),
        f"{BASE}/docs/a": page("A"),
        f"{BASE}/docs/b": page("B"),
        f"{BASE}/docs/c": page("C"),
        f"{BASE}/docs/nav-only": page("Nav"),
        f"{BASE}/docs/private/secret": page("Secret"),
    })
    c, _ = crawler(site)
    result = await c.crawl(f"{BASE}/docs/")
    assert [p.title for p in result.pages] == ["Home", "A", "B", "Nav", "C"]  # start page, then the sitemap, then links
    assert result.skipped == {f"{BASE}/docs/private/secret": "robots.txt"}
    assert not any("other.example.org" in u or "/blog/" in u or "logo.png" in u or "q=1" in u for u in site.requested)
    assert "Nav" not in result.pages[0].markdown  # nav text is dropped, but its links are followed
    assert not result.capped


async def test_page_cap_and_crawl_delay():
    links = tuple(f"/docs/p{i}" for i in range(10))
    routes = {f"{BASE}/robots.txt": (200, "User-agent: *\nCrawl-delay: 2\n", {"content-type": "text/plain"}),
              f"{BASE}/docs/": page("Home", links=links)}
    routes.update({f"{BASE}{u}": page(u) for u in links})
    site = Site(routes)
    c, sleeps = crawler(site, page_cap=3)
    result = await c.crawl(f"{BASE}/docs/")
    assert len(result.pages) == 3 and result.capped
    assert sleeps and all(s == 2.0 for s in sleeps)  # robots.txt Crawl-delay raised the 0s default


async def test_private_hosts_are_refused_before_any_request():
    site = Site({})
    c, _ = crawler(site)
    with pytest.raises(CrawlError, match="refused"):
        await c.crawl("http://intranet.local/docs/")
    assert site.requested == []


async def test_redirects_are_guarded_and_never_leave_the_site():
    guarded: list[str] = []

    async def guard(host: str) -> None:
        guarded.append(host)
        await ok_guard(host)

    site = Site({
        f"{BASE}/docs/": page("Home", links=("/docs/old", "/docs/meta")),
        f"{BASE}/docs/old": (301, "", {"location": f"{BASE}/docs/new"}),
        f"{BASE}/docs/new": page("New"),
        f"{BASE}/docs/meta": (302, "", {"location": "http://169.254.169.254/latest/meta-data/"}),
    })
    c = Crawler(client=site.client, guard=guard, limits=CrawlLimits(delay_seconds=0))
    result = await c.crawl(f"{BASE}/docs/")
    assert [p.title for p in result.pages] == ["Home", "New"]
    assert "off the site" in result.skipped[f"{BASE}/docs/meta"]
    assert "http://169.254.169.254/latest/meta-data/" not in site.requested
    assert guarded.count("docs.example.com") >= 4  # robots, sitemap, and every page and hop


async def test_robots_server_error_disallows_everything_and_noindex_is_honoured():
    site = Site({f"{BASE}/robots.txt": (503, "busy", {"content-type": "text/plain"}), f"{BASE}/docs/": page("Home")})
    c, _ = crawler(site)
    result = await c.crawl(f"{BASE}/docs/")
    assert result.pages == [] and result.skipped[f"{BASE}/docs/"] == "robots.txt"

    hidden = "<html><head><meta name='robots' content='noindex, nofollow'></head><body><p>Hidden</p><a href='/docs/x'>x</a></body></html>"
    site = Site({f"{BASE}/docs/": (200, hidden, {"content-type": "text/html"}), f"{BASE}/docs/x": page("X")})
    c, _ = crawler(site)
    result = await c.crawl(f"{BASE}/docs/")
    assert result.pages == [] and result.skipped[f"{BASE}/docs/"] == "noindex"
    assert f"{BASE}/docs/x" not in site.requested


async def test_oversized_responses_are_cut():
    site = Site({f"{BASE}/docs/": page("Big", body="word " * 50000)})
    c, _ = crawler(site, max_bytes=5000)
    result = await c.crawl(f"{BASE}/docs/")
    assert len(result.pages) == 1 and len(result.pages[0].markdown) < 5000


def test_html_to_markdown_keeps_content_and_drops_chrome():
    raw = """<html><head><title>Billing | Klasio</title></head><body>
    <header class="site-header"><a href="/">Home</a></header><div class="sidebar">Side menu</div>
    <main><article><header><h1>Billing  FAQ</h1></header>
    <p>Plans are billed <strong>monthly</strong>. See <a href="/docs/plans">plans</a>.</p>
    <h2>Limits</h2><ul><li>5 sites<li>10 GB</ul>
    <pre><code>curl -X POST https://api.example.com
  --data x</code></pre>
    <table><tr><th>Plan</th><th>Price</th></tr><tr><td>Pro</td><td>$9</td></tr></table>
    <script>alert('x')</script><div class="cookie-consent">We use cookies</div><div hidden>secret</div>
    </article></main><footer>(c) Klasio</footer></body></html>"""
    doc = html_to_markdown(raw, base_url="https://docs.klasio.com/docs/billing")
    assert doc.title == "Billing FAQ"
    md = doc.markdown
    assert md.startswith("# Billing FAQ")
    assert "Plans are billed **monthly**. See [plans](https://docs.klasio.com/docs/plans)." in md
    assert "## Limits\n\n- 5 sites\n- 10 GB" in md
    assert "```\ncurl -X POST https://api.example.com\n  --data x\n```" in md
    assert "| Plan | Price |\n|---|---|\n| Pro | $9 |" in md
    for chrome in ("Side menu", "alert", "cookies", "(c) Klasio", "secret", "Home"):
        assert chrome not in md


def test_same_site_ignores_www_but_not_other_hosts():
    assert same_site("https://www.example.com/a", "https://example.com/b")
    assert not same_site("https://example.com.evil.net/", "https://example.com/")
    assert not same_site("https://example.com:8443/", "https://example.com/")


def test_code_blocks_stay_literal():
    md = html_to_markdown("<main><pre><code>uvx <a href='/x'>ruff@0.9</a> check\n</code></pre></main>").markdown
    assert md == "```\nuvx ruff@0.9 check\n```"


async def test_rate_limits_outages_and_timeouts_are_transient_but_missing_pages_are_not():
    site = Site({
        f"{BASE}/robots.txt": (200, "User-agent: *\nDisallow: /docs/private/\n", {"content-type": "text/plain"}),
        f"{BASE}/docs/": page("Home", links=("/docs/busy", "/docs/down", "/docs/slow", "/docs/missing", "/docs/private/x", "/docs/away",
                                             "/docs/file")),
        f"{BASE}/docs/busy": (429, "slow down", {"content-type": "text/plain"}),
        f"{BASE}/docs/down": (503, "maintenance", {"content-type": "text/plain"}),
        f"{BASE}/docs/away": (302, "", {"location": "https://other.example.org/"}),
        f"{BASE}/docs/file": (200, "zip", {"content-type": "application/zip"}),
    })
    handle = site.handle

    def timing_out(request: httpx.Request) -> httpx.Response:
        if str(request.url).endswith("/docs/slow"):
            raise httpx.ConnectTimeout("timed out", request=request)
        return handle(request)

    site.client = httpx.AsyncClient(transport=httpx.MockTransport(timing_out))
    c, _ = crawler(site)
    result = await c.crawl(f"{BASE}/docs/")
    assert [p.title for p in result.pages] == ["Home"]
    assert set(result.skipped) == {f"{BASE}/docs/{p}" for p in ("busy", "down", "slow", "missing", "nav-only", "private/x",
                                                                       "away", "file")}
    assert result.transient == 3  # 429, 503 and the timeout; not the 404s, robots.txt, the off-site redirect or the zip
    assert not result.capped
