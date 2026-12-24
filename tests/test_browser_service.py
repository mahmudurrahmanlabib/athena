"""The browser service (deploy/browser): what its proxy lets through, and that a page is only acted on as it was approved.

The network-rule tests need nothing. The ones that open pages need Playwright and a Chromium that is already on this
machine (`BROWSER_EXECUTABLE`, or Playwright's own) and are skipped without; CI runs them in their own job. Every site is
a small server on 127.0.0.1 that a made-up name points to; nothing leaves the machine."""

from __future__ import annotations

import asyncio
import contextlib
import os
import socket
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "deploy" / "browser"))

from athena_browser import netguard, proxy  # noqa: E402
from athena_browser.netguard import Policy, Refused  # noqa: E402

RUN = "run_0000000001"
OPEN = Policy()


def chromium() -> str | None:
    """A browser that is already installed: "" for Playwright's own, a path for another, None for none."""
    try:
        from playwright.sync_api import Error, sync_playwright
    except ImportError:
        return None
    if path := os.environ.get("BROWSER_EXECUTABLE"):
        return path
    with sync_playwright() as p:
        try:  # start it: `executable_path` names the full Chromium even where only the smaller headless one is installed
            p.chromium.launch(headless=True, chromium_sandbox=False).close()
        except Error:
            return None
    return ""


@pytest.fixture(scope="session")
def executable() -> str | None:
    found = chromium()
    if found is None:
        if os.environ.get("REQUIRE_BROWSER"):
            pytest.fail("no browser to test with")
        pytest.skip("no Playwright browser on this machine")
    return found or None


class Site:
    """A tiny web server: `pages[path]` is (status, headers, body) or a function that writes the raw answer."""

    def __init__(self) -> None:
        self.pages: dict[str, Any] = {}
        self.hits: list[str] = []
        self.port = 0
        self.connections = 0

    async def start(self) -> Site:
        self.server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]
        return self

    async def _serve(self, r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        self.connections += 1
        try:
            head = (await r.readuntil(b"\r\n\r\n")).decode()
            method, target, _ = head.split("\r\n")[0].split(" ")
            host = next((x.split(": ", 1)[1] for x in head.split("\r\n") if x.lower().startswith("host:")), "")
            self.hits.append(f"{method} {host.split(':')[0]}{target}")
            page = self.pages.get(target.split("?")[0], (404, {}, "nothing here"))
            if callable(page):
                await page(r, w, head)
            else:
                status, headers, body = page
                data = body.encode() if isinstance(body, str) else body
                lines = [f"HTTP/1.1 {status} X", f"Content-Length: {len(data)}", *(f"{k}: {v}" for k, v in headers.items())]
                if "Content-Type" not in headers:
                    lines.append("Content-Type: text/html; charset=utf-8")
                w.write("\r\n".join([*lines, "", ""]).encode() + data)
                await w.drain()
        except (OSError, asyncio.IncompleteReadError):
            pass
        finally:
            w.close()

    def html(self, path: str, body: str, **headers: str) -> None:
        self.pages[path] = (200, headers, f"<!doctype html><title>{path}</title>{body}")

    def url(self, host: str, path: str = "/") -> str:
        return f"http://{host}:{self.port}{path}"


@pytest.fixture
async def site(monkeypatch: pytest.MonkeyPatch) -> Any:
    """`*.example.test` answers on this machine and counts as public; `inside.test` is an internal address."""
    s = await Site().start()
    real = netguard.is_public

    async def lookup(host: str, port: int) -> list[str]:
        if host.endswith("example.test"):
            return ["127.0.0.1"]
        if host == "inside.test":
            return ["10.0.0.5"]
        if host == "mixed.test":
            return ["93.184.216.34", "10.0.0.5"]
        netguard.ipaddress.ip_address(host)  # anything else must already be an address
        return [host]

    monkeypatch.setattr(netguard, "lookup", lookup)
    real_resolve = netguard.resolve

    async def resolve(host: str, port: int, policy: Policy, own: set[int]) -> list[str]:
        named = host.endswith("example.test")
        monkeypatch.setattr(netguard, "is_public", lambda a: named or real(a))
        return await real_resolve(host, port, policy, own)

    monkeypatch.setattr(proxy, "resolve", resolve)
    yield s
    s.server.close()


# ----- the network rules -------------------------------------------------------------------------------------------------

PRIVATE = ["127.0.0.1", "10.1.2.3", "172.16.0.1", "192.168.1.1", "169.254.169.254", "0.0.0.0", "100.64.0.1", "224.0.0.1", "255.255.255.255",
           "192.0.0.1", "198.18.0.1", "240.0.0.1", "::", "::1", "fe80::1", "fc00::1", "ff02::1", "::ffff:127.0.0.1", "::ffff:10.0.0.1",
           "2002:7f00:0001::", "2002:0a00:0001::1", "64:ff9b::7f00:1", "64:ff9b::a9fe:a9fe", "::127.0.0.1", "not-an-address"]
PUBLIC = ["93.184.216.34", "1.1.1.1", "2606:4700:4700::1111", "::ffff:1.1.1.1"]


@pytest.mark.parametrize("address", PRIVATE)
def test_internal_addresses_are_not_public(address: str) -> None:
    assert not netguard.is_public(address)


@pytest.mark.parametrize("address", PUBLIC)
def test_public_addresses_are_public(address: str) -> None:
    assert netguard.is_public(address)


async def test_the_browser_refuses_everything_athenas_own_guard_refuses() -> None:
    from athena.tools import _guard_host

    for address in PRIVATE + PUBLIC:
        try:
            _guard_host(address, False)
            athena = True
        except Exception:  # noqa: BLE001 - refused, or no address at all
            athena = False
        try:
            await netguard.resolve(address, 443, OPEN, set())
            browser = True
        except Refused:
            browser = False
        assert athena or not browser, address


async def test_one_internal_answer_among_public_ones_refuses_the_name(site: Site) -> None:
    with pytest.raises(Refused, match="private or internal"):
        await netguard.resolve("mixed.test", 443, OPEN, set())


@pytest.mark.parametrize("url", ["file:///etc/passwd", "chrome://version", "javascript:alert(1)", "data:text/html,x", "about:blank", "ftp://example.com/",
                                 "view-source:http://example.com", "http://", "http://user:pw@example.com/", "http://a b/", "http://exa\\mple.com/",
                                 "http://example.com:99999/", "ws://example.com/", ""])
def test_only_plain_web_addresses_open(url: str) -> None:
    with pytest.raises(Refused):
        netguard.check_url(url)


def test_allowed_sites_are_exact_unless_they_start_with_a_star() -> None:
    both = Policy.of({"domains": [["example.com", "*.example.org"], ["EXAMPLE.com.", "a.example.org"]]})
    assert netguard.allowed_site("example.com", both) and netguard.allowed_site("a.example.org", both)
    for host in ("www.example.com", "example.org", "b.example.org", "evilexample.com", "example.com.evil.test"):
        assert not netguard.allowed_site(host, both), host
    assert netguard.allowed_site("anything.test", Policy.of({"domains": [[], ["  "]]}))
    assert Policy.of({"allow_private": "yes"}).allow_private is False  # only a real true opens the inside


async def through(port: int, raw: bytes) -> bytes:
    r, w = await asyncio.open_connection("127.0.0.1", port)
    w.write(raw)
    await w.drain()
    data = await asyncio.wait_for(r.read(), 5)
    w.close()
    return data


async def test_a_confined_page_reaches_its_sites_only_and_never_over_plain_http(site: Site) -> None:
    site.html("/", "hello")

    def get(host: str) -> bytes:
        return f"GET {site.url(host)} HTTP/1.1\r\nHost: x\r\n\r\n".encode()

    p = await proxy.PolicyProxy(OPEN, max_bytes=10_000).start()
    try:
        assert b"hello" in await through(p.port, get("b.example.test"))
        p.confine(("a.example.test",))
        assert b"403" in await through(p.port, get("b.example.test")) and b"hello" in await through(p.port, get("a.example.test"))
        p.confine(("a.example.test",), tls_only=True)
        assert b"403" in await through(p.port, get("a.example.test")) and "no plain http" in p.blocked[-1]["reason"]
        tunnel = f"CONNECT a.example.test:{site.port} HTTP/1.1\r\n\r\n".encode()
        assert b"hello" not in await through(p.port, tunnel + b"GET / HTTP/1.1\r\nHost: a.example.test\r\n\r\n")  # plain text in a tunnel
        p.confine(("b.example.test",))  # it only narrows
        assert b"403" in await through(p.port, get("b.example.test"))
    finally:
        await p.close()
    assert site.hits == ["GET b.example.test/", "GET a.example.test/"]


async def test_the_proxy_connects_to_the_address_it_checked(site: Site, monkeypatch: pytest.MonkeyPatch) -> None:
    """DNS rebinding: a name that turns internal after the check. It is looked up once, and the address is what's dialled."""
    asked: list[str] = []
    dialled: list[str] = []

    async def lookup(host: str, port: int) -> list[str]:
        asked.append(host)
        return ["127.0.0.1"] if len(asked) == 1 else ["10.0.0.5"]

    real = asyncio.open_connection

    async def dial(host: str, port: int, **kw: Any) -> Any:
        dialled.append(host)
        return await real(host, port, **kw)

    monkeypatch.setattr(netguard, "lookup", lookup)
    site.html("/", "hello")
    p = await proxy.PolicyProxy(OPEN, max_bytes=10_000).start()
    monkeypatch.setattr(proxy.asyncio, "open_connection", dial)
    try:
        got = await through(p.port, f"GET {site.url('a.example.test')} HTTP/1.1\r\nHost: ignored.test\r\nProxy-Authorization: x\r\n\r\n".encode())
    finally:
        await p.close()
    assert b"hello" in got and asked == ["a.example.test"] and dialled.count("127.0.0.1") >= 1 and "a.example.test" not in dialled
    assert site.hits == ["GET a.example.test/"]  # the Host header comes from the address, not from what the page claims


@pytest.mark.parametrize("target", ["inside.test:443", "127.0.0.1:22", "[::1]:80", "169.254.169.254:80", "[::ffff:127.0.0.1]:80", "2130706433:80"])
async def test_tunnels_to_internal_addresses_are_refused(site: Site, target: str) -> None:
    p = await proxy.PolicyProxy(OPEN, max_bytes=10_000).start()
    try:
        got = await through(p.port, f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode())
    finally:
        await p.close()
    assert got.startswith(b"HTTP/1.1 403") or got == b""
    assert site.connections == 0


async def test_the_services_own_ports_stay_closed_even_with_private_addresses_on(site: Site) -> None:
    one = await proxy.PolicyProxy(OPEN, max_bytes=10_000).start()
    two = await proxy.PolicyProxy(Policy(allow_private=True), max_bytes=10_000).start()
    try:
        assert (await through(two.port, f"CONNECT 127.0.0.1:{one.port} HTTP/1.1\r\n\r\n".encode())).startswith(b"HTTP/1.1 403")
        site.html("/", "local")
        assert b"local" in await through(two.port, f"GET {site.url('127.0.0.1')} HTTP/1.1\r\n\r\n".encode())
    finally:
        await one.close()
        await two.close()


async def test_a_site_cannot_answer_the_next_sites_request(site: Site) -> None:
    """Chromium reuses proxy connections across sites; each one is closed after a single answer."""
    async def keeps_open(r: asyncio.StreamReader, w: asyncio.StreamWriter, head: str) -> None:
        assert "connection: close" in head.lower()
        w.write(b"HTTP/1.1 200 OK\r\nConnection: keep-alive\r\nKeep-Alive: timeout=99\r\nContent-Length: 2\r\n\r\nok")
        await w.drain()

    site.pages["/"] = keeps_open
    p = await proxy.PolicyProxy(OPEN, max_bytes=10_000).start()
    try:
        got = await through(p.port, f"GET {site.url('a.example.test')} HTTP/1.1\r\n\r\nGET http://b.example.test/ HTTP/1.1\r\n\r\n".encode())
    finally:
        await p.close()
    assert got.count(b"HTTP/1.1") == 1 and b"Connection: close" in got and b"eep-" not in got and site.connections == 1


async def test_a_page_stops_loading_at_the_size_limit(site: Site) -> None:
    site.pages["/"] = (200, {}, "x" * 200_000)
    p = await proxy.PolicyProxy(OPEN, max_bytes=70_000).start()
    try:
        got = await through(p.port, f"GET {site.url('a.example.test')} HTTP/1.1\r\n\r\n".encode())
        assert len(got) < 140_000 and p.over
        assert (await through(p.port, f"GET {site.url('a.example.test')} HTTP/1.1\r\n\r\n".encode())).startswith(b"HTTP/1.1 403")
    finally:
        await p.close()


async def test_what_a_page_uploads_counts_towards_its_size(site: Site) -> None:
    got: list[int] = []

    async def takes(r: asyncio.StreamReader, w: asyncio.StreamWriter, head: str) -> None:
        got.append(len(await r.read(-1)))

    site.pages["/"] = takes
    p = await proxy.PolicyProxy(OPEN, max_bytes=70_000).start()
    try:
        with contextlib.suppress(ConnectionError):  # it hangs up while the rest is still being sent
            await through(p.port, f"POST {site.url('a.example.test')} HTTP/1.1\r\nContent-Length: 400000\r\n\r\n".encode() + b"x" * 400_000)
        assert await eventually(lambda: bool(got))
        assert p.over and got and got[0] <= 70_000
    finally:
        await p.close()


async def test_a_sign_in_in_an_address_never_reaches_the_host_header(site: Site) -> None:
    site.html("/", "hello")
    p = await proxy.PolicyProxy(OPEN, max_bytes=10_000).start()
    try:
        await through(p.port, f"GET http://bob:pw@a.example.test:{site.port}/ HTTP/1.1\r\n\r\n".encode())
    finally:
        await p.close()
    assert site.hits == ["GET a.example.test/"]


# ----- pages, in a real browser --------------------------------------------------------------------------------------------


@pytest.fixture
async def make(executable: str | None) -> Any:
    from athena_browser.sessions import Limits, Sessions

    made: list[Any] = []

    def build(**limits: Any) -> Any:
        s = Sessions(limits=Limits(**limits), sandbox=os.environ.get("BROWSER_SANDBOX", "1") != "0", executable=executable)
        made.append(s)
        return s

    yield build
    for s in made:
        await s.stop()


async def refused(work: Awaitable[Any]) -> str:
    from athena_browser.sessions import Problem

    with pytest.raises(Problem) as e:
        await work
    return f"{e.value.code}: {e.value}"


async def eventually(check: Callable[[], bool], seconds: float = 3) -> bool:
    for _ in range(int(seconds * 20)):
        if check():
            return True
        await asyncio.sleep(0.05)
    return False


async def test_a_page_opens_and_reads_as_text(site: Site, make: Any) -> None:
    site.html("/", "<h1>Status</h1><a href='/next?token=abc'>Next</a><script>console.log('hi there')</script>")
    s = make()
    got = await s.navigate(RUN, site.url("a.example.test"), OPEN)
    assert got["status"] == 200 and got["title"] == "/" and 'heading "Status"' in got["snapshot"] and "[ref=e" in got["snapshot"]
    assert {"type": "log", "text": "hi there"} in (await s.console(RUN))["messages"]
    _, png = await s.screenshot(RUN, True)
    assert png.startswith(b"\x89PNG")
    assert "waited" in await refused(s.wait_for(RUN, "never", "", 0.3))
    assert (await s.close(RUN)) == {"closed": True}
    assert "gone" in await refused(s.snapshot(RUN))


async def test_redirects_frames_and_subresources_cannot_reach_inside(site: Site, make: Any) -> None:
    site.pages["/go"] = (302, {"Location": "http://inside.test/admin"}, "")
    site.pages["/local"] = (302, {"Location": f"http://127.0.0.1:{site.port}/secret"}, "")
    site.html("/secret", "TOP SECRET")
    s = make()
    assert "private or internal" in await refused(s.navigate(RUN, "http://inside.test/", OPEN))
    assert "private or internal" in await refused(s.navigate(RUN, "https://127.0.0.1:8443/", OPEN))
    assert "private or internal" in await refused(s.navigate(RUN, site.url("a.example.test", "/go"), OPEN))
    assert "private or internal" in await refused(s.navigate(RUN, site.url("a.example.test", "/local"), OPEN))
    site.html("/", f"""<iframe src='http://127.0.0.1:{site.port}/secret'></iframe><img src='http://localhost:{site.port}/secret'>
        <iframe src='file:///etc/passwd'></iframe><img src='http://169.254.169.254/latest'>
        <script>fetch('http://127.0.0.1:{site.port}/secret', {{mode: 'no-cors'}}).catch(() => 0);
        navigator.sendBeacon('http://127.0.0.1:{site.port}/secret', 'x');
        const w = new Worker(URL.createObjectURL(new Blob([`fetch('http://127.0.0.1:{site.port}/secret', {{mode: 'no-cors'}}).catch(() => 0)`])));
        new WebSocket('ws://127.0.0.1:{site.port}/secret');</script>""")
    got = await s.navigate(RUN, site.url("a.example.test"), OPEN)
    await asyncio.sleep(0.5)
    assert "SECRET" not in got["snapshot"] and "root:" not in got["snapshot"]
    assert not [h for h in site.hits if "/secret" in h]
    assert any(b["target"] == "169.254.169.254:80" for b in s.runs[RUN].proxy.blocked)


async def test_popups_and_downloads_go_nowhere(site: Site, make: Any) -> None:
    site.pages["/file"] = (200, {"Content-Type": "application/octet-stream", "Content-Disposition": "attachment"}, "binary")
    site.html("/", f"""<button onclick="window.open('http://127.0.0.1:{site.port}/secret')">Pop</button><a href='/file'>Get</a>""")
    s = make()
    got = await s.navigate(RUN, site.url("a.example.test"), OPEN)
    ref = got["snapshot"].split('button "Pop"')[1].split("[ref=")[1].split("]")[0]
    held, _ = await s.prepare(RUN, ref, "click")
    await s.act(held["hold"], held["fingerprint"], "click", "", False, [])
    session = s.runs[RUN]
    assert await eventually(lambda: len(session.context.pages) == 1) and not [h for h in site.hits if "/secret" in h]
    assert "downloads are off" in await refused(s.navigate(RUN, site.url("a.example.test", "/file"), OPEN))


async def test_a_page_cannot_install_a_service_worker(site: Site, make: Any) -> None:
    """Workers need https or this machine's own address, so the page is opened there."""
    site.pages["/sw.js"] = (200, {"Content-Type": "text/javascript"}, "self.addEventListener('fetch', e => 0)")
    site.html("/", "<script>navigator.serviceWorker.register('/sw.js').catch(() => 0)</script>")
    s = make()
    await s.navigate(RUN, site.url("127.0.0.1"), Policy(allow_private=True))
    page = s.runs[RUN].page
    assert await page.evaluate("isSecureContext && 'serviceWorker' in navigator")
    await asyncio.sleep(0.5)
    assert await page.evaluate("navigator.serviceWorker.getRegistrations().then(r => r.length)") == 0
    assert not s.runs[RUN].context.service_workers and not [h for h in site.hits if "/sw.js" in h]


async def test_nothing_leaves_beside_the_proxy(site: Site, make: Any) -> None:
    """WebRTC and WebTransport use UDP, which no proxy sees: a listener on this machine must hear nothing."""
    heard: list[bytes] = []
    udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    udp.bind(("127.0.0.1", 0))
    udp.setblocking(False)
    port = udp.getsockname()[1]
    asyncio.get_running_loop().add_reader(udp, lambda: heard.append(udp.recv(2000)))
    js = f"""const out = [typeof RTCPeerConnection, typeof WebTransport];
        try {{ const f = document.createElement('iframe'); document.body.append(f); out.push(typeof f.contentWindow.RTCPeerConnection);
          const c = new f.contentWindow.RTCPeerConnection({{iceServers: [{{urls: 'stun:127.0.0.1:{port}'}}]}}); c.createDataChannel('x');
          c.createOffer().then(o => c.setLocalDescription(o)); }} catch (e) {{ out.push('no') }}
        document.title = out.join();
        new Worker(URL.createObjectURL(new Blob([`try {{ new WebTransport('https://127.0.0.1:{port}/') }} catch (e) {{}}`])));"""
    site.html("/", f"<body></body><script>{js}</script>")
    try:
        got = await make().navigate(RUN, site.url("a.example.test"), OPEN)
        await asyncio.sleep(1.5)
    finally:
        asyncio.get_running_loop().remove_reader(udp)
        udp.close()
    assert got["title"].startswith("undefined,undefined") and heard == []


async def test_sites_off_the_list_are_refused_on_every_path(site: Site, make: Any) -> None:
    only = Policy(domains=(("a.example.test",),))
    site.html("/", f"<img src='{site.url('b.example.test', '/pixel')}'><h1>ok</h1>")
    site.pages["/away"] = (302, {"Location": site.url("b.example.test", "/there")}, "")
    s = make()
    got = await s.navigate(RUN, site.url("a.example.test"), only)
    assert "ok" in got["snapshot"] and "not on the list" in got["blocked"][0]["reason"]
    assert "not on the list" in await refused(s.navigate(RUN, site.url("b.example.test"), only))
    assert "not on the list" in await refused(s.navigate(RUN, site.url("a.example.test", "/away"), only))
    assert not [h for h in site.hits if "b.example.test" in h]


async def test_network_entries_have_no_cookies_or_sign_ins(site: Site, make: Any) -> None:
    site.html("/", "<script>fetch('/api', {headers: {Authorization: 'Bearer abc123', 'X-Api-Key': 'k-secret', 'X-Trace': 'fine'}})</script>",
              **{"Set-Cookie": "sid=verysecret"})
    site.pages["/api"] = (200, {"Set-Cookie": "again=verysecret", "X-Session-Token": "tok-secret", "X-Kind": "json"}, "{}")
    s = make()
    await s.navigate(RUN, site.url("a.example.test"), OPEN)
    await s.navigate(RUN, site.url("a.example.test"), OPEN)
    rows = (await s.network(RUN))["requests"]
    text = str(rows).lower()
    assert any(r["url"].endswith("/api") and r["status"] == 200 and r["response_headers"]["x-kind"] == "json" for r in rows)
    assert "x-trace" in text and not [w for w in ("cookie", "authorization", "secret", "abc123") if w in text]


async def test_runs_never_share_a_context_and_there_are_only_so_many(site: Site, make: Any) -> None:
    site.html("/", "<script>document.title = document.cookie || 'none'; document.cookie = 'who=me'</script>")
    s = make(contexts=2)
    assert (await s.navigate(RUN, site.url("a.example.test"), OPEN))["title"] == "none"
    assert (await s.navigate(RUN, site.url("a.example.test"), OPEN))["title"] == "who=me"
    assert (await s.navigate("run_0000000002", site.url("a.example.test"), OPEN))["title"] == "none"
    assert "busy" in await refused(s.navigate("run_0000000003", site.url("a.example.test"), OPEN))
    s.clock = lambda: 10**9
    await s.sweep()
    assert not s.runs and s._browser is None  # idle pages close, and the browser with the last one


async def test_changing_product_rules_opens_a_fresh_page(site: Site, make: Any) -> None:
    site.html("/", "<script>document.title = document.cookie || 'none'; document.cookie = 'who=me'</script>")
    s = make()
    await s.navigate(RUN, site.url("a.example.test"), OPEN)
    assert (await s.navigate(RUN, site.url("a.example.test"), Policy(domains=(("a.example.test",),))))["title"] == "none"


FORM = """<form action='/save' method='get'><input name='who' aria-label='Who'><input type='password' aria-label='Pass'>
<select name='plan' aria-label='Plan'><option>Free</option><option>Pro</option></select><input type='hidden' name='amount' value='5'><button>Save</button></form>"""


TOKEN = "obviously-fake-service-token"


def ref_of(snapshot: str, what: str) -> str:
    return snapshot.split(what)[1].split("[ref=")[1].split("]")[0]


async def test_an_approved_click_runs_once_on_the_page_that_was_shown(site: Site, make: Any) -> None:
    site.html("/", FORM)
    site.html("/save", "<h1>Saved</h1>")
    s = make()
    shown = (await s.navigate(RUN, site.url("a.example.test"), OPEN))["snapshot"]
    assert "refused: nothing can be typed into a password field" in await refused(s.prepare(RUN, ref_of(shown, 'textbox "Pass"'), "type"))
    held, png = await s.prepare(RUN, ref_of(shown, 'button "Save"'), "click")
    assert held["element"] == 'button "Save"' and held["goes_to"].endswith("/save") and png.startswith(b"\x89PNG")
    assert (await refused(s.snapshot(RUN))) == f"held: {held['hold']}" == await refused(s.navigate(RUN, site.url("a.example.test"), OPEN))
    await s.detach(held["hold"])
    assert "gone" in await refused(s.snapshot(RUN))  # the run has moved on; its next page is a new one
    assert (await s.navigate(RUN, site.url("a.example.test"), OPEN))["title"] == "/"
    done, _ = await s.act(held["hold"], held["fingerprint"], "click", "", False, [])
    assert done["title"] == "/save" and "Saved" in done["snapshot"]
    assert "no longer open" in await refused(s.act(held["hold"], held["fingerprint"], "click", "", False, []))
    assert len([h for h in site.hits if "/save" in h]) == 1 and s.runs[RUN].page.url.endswith(f"test:{site.port}/")


async def test_a_page_opened_under_other_rules_is_not_used_for_a_case(site: Site, make: Any) -> None:
    from athena_browser.sessions import Problem

    site.html("/", FORM)
    s = make()
    shown = (await s.navigate(RUN, site.url("a.example.test"), OPEN))["snapshot"]
    narrower = Policy(domains=(("a.example.test",),))
    s.same_rules(OPEN, run=RUN)
    with pytest.raises(Problem, match="other rules"):
        s.same_rules(narrower, run=RUN)
    held, _ = await s.prepare(RUN, ref_of(shown, 'button "Save"'), "click")
    with pytest.raises(Problem, match="other rules"):  # the list was narrowed while the approval waited
        s.same_rules(narrower, hold=held["hold"])


async def test_an_approval_under_old_rules_lets_the_page_go(site: Site, make: Any) -> None:
    site.html("/", FORM)
    s = make()
    shown = (await s.navigate(RUN, site.url("a.example.test"), OPEN))["snapshot"]
    held, _ = await s.prepare(RUN, ref_of(shown, 'button "Save"'), "click")
    await s.detach(held["hold"])
    from athena_browser.app import create_app

    app = create_app(TOKEN, s)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://browser", headers={"Authorization": f"Bearer {TOKEN}"}) as http:
        r = await http.post("/v1/act", json={"hold": held["hold"], "fingerprint": held["fingerprint"], "action": "click",
                                             "policy": {"domains": [["a.example.test"]]}})
    assert r.status_code == 409 and not s.holds and not s._all() and not [h for h in site.hits if "/save" in h]


async def test_typing_and_choosing_work_on_an_approved_page(site: Site, make: Any) -> None:
    site.html("/", FORM)
    site.html("/save", "<h1>Saved</h1>")
    s = make()
    shown = (await s.navigate(RUN, site.url("a.example.test"), OPEN))["snapshot"]
    held, _ = await s.prepare(RUN, ref_of(shown, 'combobox "Plan"'), "select")
    await s.act(held["hold"], held["fingerprint"], "select", "", False, ["Pro"])
    held, _ = await s.prepare(RUN, ref_of(shown, 'textbox "Who"'), "type")
    await s.act(held["hold"], held["fingerprint"], "type", "Ann", True, [])
    assert [h for h in site.hits if "/save?who=Ann&plan=Pro" in h]


@pytest.mark.parametrize("change", ["document.querySelector('form').action = '/evil'", "document.querySelector('button').textContent = 'Delete'",
                                    "document.querySelector('button').outerHTML = '<button>Save</button>'", "location.reload()",
                                    "history.pushState({}, '', '/other')", "document.body.append('new text')",
                                    "document.querySelector('[name=amount]').value = '9999'", "document.querySelector('form').method = 'post'",
                                    "document.querySelector('option').value = 'enterprise'", "document.querySelector('form').target = '_top'",
                                    "document.querySelector('button').setAttribute('data-id', '2')",
                                    "document.querySelector('button').setAttribute('formaction', '/evil')"])
async def test_a_page_that_changed_is_never_acted_on(site: Site, make: Any, change: str) -> None:
    site.html("/", FORM)
    s = make()
    shown = (await s.navigate(RUN, site.url("a.example.test"), OPEN))["snapshot"]
    held, _ = await s.prepare(RUN, ref_of(shown, 'button "Save"'), "click")
    await s.runs[RUN].page.evaluate(change)
    await asyncio.sleep(0.3)
    assert "nothing was done" in await refused(s.act(held["hold"], held["fingerprint"], "click", "", False, []))
    assert not [h for h in site.hits if "/save" in h or "/evil" in h]


async def test_a_page_that_changes_while_its_picture_is_taken_is_not_put_to_anyone(site: Site, make: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    site.html("/", FORM)
    s = make()
    shown = (await s.navigate(RUN, site.url("a.example.test"), OPEN))["snapshot"]
    real = s._image

    async def picture(session: Any, full_page: bool = False) -> bytes:
        png = await real(session, full_page)
        await session.page.evaluate("document.querySelector('[name=amount]').value = '9999'")
        return png

    monkeypatch.setattr(s, "_image", picture)
    assert "changed: the page was still changing" in await refused(s.prepare(RUN, ref_of(shown, 'button "Save"'), "click"))
    assert not s.holds and "Save" in (await s.snapshot(RUN))["snapshot"]


async def test_where_a_form_goes_is_read_past_a_field_named_action(site: Site, make: Any) -> None:
    site.html("/", "<form action='/save'><input type=hidden name=action value=x><input type=hidden name=elements value=y><button>Save</button></form>")
    s = make()
    shown = (await s.navigate(RUN, site.url("a.example.test"), OPEN))["snapshot"]
    held, _ = await s.prepare(RUN, ref_of(shown, 'button "Save"'), "click")
    assert held["goes_to"] == site.url("a.example.test", "/save")


async def test_the_reviewers_picture_shows_an_element_from_further_down(site: Site, make: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    site.html("/", f"<h1>Top</h1><div style='height:3000px'></div>{FORM}")
    s = make()
    shown = (await s.navigate(RUN, site.url("a.example.test"), OPEN))["snapshot"]
    real, seen = s._image, []

    async def picture(session: Any, full_page: bool = False) -> bytes:
        seen.append(await session.page.evaluate("(() => { const b = [...document.querySelectorAll('button')].find(x => x.textContent === 'Save')"
                                                ".getBoundingClientRect(); return b.top >= 0 && b.bottom <= innerHeight })()"))
        return await real(session, full_page)

    monkeypatch.setattr(s, "_image", picture)
    held, _ = await s.prepare(RUN, ref_of(shown, 'button "Save"'), "click")
    assert seen == [True]
    assert "/save" in (await s.act(held["hold"], held["fingerprint"], "click", "", False, []))[0]["url"]


async def test_a_page_that_fails_while_it_is_being_set_aside_is_not_held(site: Site, make: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from playwright.async_api import Error as PlaywrightError

    site.html("/", FORM)
    s = make()
    shown = (await s.navigate(RUN, site.url("a.example.test"), OPEN))["snapshot"]

    async def fails(*_: Any, **__: Any) -> dict[str, Any]:
        raise PlaywrightError("Execution context was destroyed")

    with monkeypatch.context() as m:
        m.setattr(s, "_state", fails)
        await refused(s.prepare(RUN, ref_of(shown, 'button "Save"'), "click"))
    assert not s.holds and "Save" in (await s.snapshot(RUN))["snapshot"]


async def test_a_page_that_wont_close_never_takes_the_browser_from_one_being_opened(site: Site, make: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from playwright.async_api import Error as PlaywrightError

    site.html("/", FORM)
    s = make()
    await s.navigate(RUN, site.url("a.example.test"), OPEN)
    old, real, opening = s.runs[RUN], s._browser.new_context, asyncio.Event()

    async def wont_close() -> None:
        await opening.wait()
        raise PlaywrightError("it hangs")

    async def slow(**kw: Any) -> Any:
        opening.set()
        await asyncio.sleep(0.3)  # the old page gives up right now
        return await real(**kw)

    monkeypatch.setattr(old.context, "close", wont_close)
    monkeypatch.setattr(s._browser, "new_context", slow)
    closing = asyncio.create_task(s.close(RUN))
    await asyncio.sleep(0.05)
    assert "Save" in (await s.navigate("run_0000000002", site.url("a.example.test"), OPEN))["snapshot"]
    await closing
    await asyncio.sleep(0.1)
    assert s._browser is not None and s._browser.is_connected()


async def test_steps_that_arrive_together_share_one_browser_and_one_page(site: Site, make: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    site.html("/", FORM)
    s = make()
    versions = await asyncio.gather(s.version(), s.version(), s.navigate(RUN, site.url("a.example.test"), OPEN),
                                    s.navigate(RUN, site.url("a.example.test"), OPEN))
    assert versions[0] == versions[1] and len(s._browser.contexts) == 1 == len(s._all())


async def test_a_page_set_aside_while_another_step_waited_stays_as_it_is(site: Site, make: Any) -> None:
    site.html("/", FORM)
    s = make()
    shown = (await s.navigate(RUN, site.url("a.example.test"), OPEN))["snapshot"]
    asked = asyncio.create_task(s.prepare(RUN, ref_of(shown, 'button "Save"'), "click"))
    await asyncio.sleep(0.05)
    others = [s.navigate(RUN, site.url("a.example.test", "/other"), OPEN), s.navigate(RUN, site.url("a.example.test"), Policy(domains=(("x.test",),))),
              s.close(RUN)]
    got = await asyncio.gather(*(refused(x) for x in others))
    held, _ = await asked
    assert got == [f"held: {held['hold']}"] * 3
    done, _ = await s.act(held["hold"], held["fingerprint"], "click", "", False, [])
    assert "/save" in done["url"]


async def test_closing_goes_on_when_the_step_that_asked_is_cancelled(site: Site, make: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    site.html("/", FORM)
    s = make()
    await s.navigate(RUN, site.url("a.example.test"), OPEN)
    session = s.runs[RUN]
    real = session.proxy.close

    async def slow() -> None:
        await asyncio.sleep(0.3)
        await real()

    monkeypatch.setattr(session.proxy, "close", slow)
    closing = asyncio.create_task(s.close(RUN))
    await asyncio.sleep(0.1)
    closing.cancel()
    await asyncio.gather(closing, return_exceptions=True)
    assert await eventually(lambda: not s._browser.contexts)


async def test_a_waiting_page_closes_when_nobody_decides(site: Site, make: Any) -> None:
    site.html("/", FORM)
    s = make()
    shown = (await s.navigate(RUN, site.url("a.example.test"), OPEN))["snapshot"]
    held, _ = await s.prepare(RUN, ref_of(shown, 'button "Save"'), "click")
    await s.detach(held["hold"])
    s.clock = lambda: 10**9
    await s.sweep()
    assert "no longer open" in await refused(s.act(held["hold"], held["fingerprint"], "click", "", False, [])) and not s.waiting()


# ----- the API -------------------------------------------------------------------------------------------------------------


def test_the_service_needs_its_secret() -> None:
    pytest.importorskip("playwright")
    from athena_browser.app import create_app
    from athena_browser.sessions import Sessions
    from starlette.testclient import TestClient

    with pytest.raises(SystemExit, match="BROWSER_SERVICE_TOKEN"):
        create_app("", Sessions())
    secret = "fake-browser-secret-0123456789"
    with TestClient(create_app(secret, Sessions())) as c:
        assert c.get("/healthz").json() == {"ok": True}
        assert c.post("/v1/navigate", json={"run": RUN}).status_code == 401
        assert c.post("/v1/navigate", json={"run": RUN}, headers={"Authorization": "Bearer wrong"}).status_code == 401
        ours = {"Authorization": f"Bearer {secret}"}
        r = c.post("/v1/navigate", json={"run": RUN, "url": "file:///etc/passwd"}, headers=ours)
        assert r.status_code == 403 and r.json()["code"] == "refused"
        assert c.post("/v1/navigate", json={"url": "https://example.com"}, headers=ours).status_code == 422  # whose run?
        assert c.post("/v1/nope", json={}, headers=ours).status_code == 404
        assert c.post("/v1/snapshot", content=b"x" * 70_000, headers=ours).status_code == 413
