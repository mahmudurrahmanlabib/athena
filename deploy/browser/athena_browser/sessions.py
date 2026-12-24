"""Browser contexts, one per run: opening pages, reading them, and holding one still while a person decides on a click.

A run's context is never shared with another run. It closes when Athena says the run is over, after a few idle minutes,
or when it has been open too long. A page that waits for approval is set aside (a "hold"): only the approved click can
touch it, and only while it is still exactly the page the reviewer was shown."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import re
import secrets
import time
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from playwright.async_api import Browser, BrowserContext, ElementHandle, Page, Playwright, Request, Response, async_playwright
from playwright.async_api import Error as PlaywrightError

from .netguard import Policy, Refused, check_url
from .proxy import PolicyProxy
from .scrub import Secrets
from .signin import COVER, SHOWN, Login, SignIn, SignInProblem, Sites, keep_inside, on_sites

log = logging.getLogger("athena.browser")

MB = 1024 * 1024
NOT_SHOWN = re.compile(r"cookie|auth|token|secret|session|csrf|xsrf|api-?key|password|signature|credential", re.I)
REF = re.compile(r"^(f\d+)?e\d+$")
# Nothing on a page may open a connection the proxy doesn't see. The launch switches below close the same doors again.
NO_DIRECT = """(() => { for (const n of ['RTCPeerConnection', 'webkitRTCPeerConnection', 'RTCDataChannel', 'WebTransport'])
  { try { Object.defineProperty(globalThis, n, {value: undefined, writable: false, configurable: false}); } catch (e) {} } })()"""
SWITCHES = [
    "--disable-quic",
    "--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE 127.0.0.1",
    "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
    "--webrtc-ip-handling-policy=disable_non_proxied_udp",
    "--disable-background-networking",
]
DESCRIBE = """el => {
  const cut = v => String(v == null ? '' : v).slice(0, 500);
  const link = el.closest('a[href], area[href]');
  const form = el.form || el.closest('form');
  // Read the form past any field called "action" or "elements", which would otherwise answer in its place.
  const of = name => Object.getOwnPropertyDescriptor(HTMLFormElement.prototype, name).get.call(form);
  const field = f => [f.tagName, f.type, f.name, f.value, f.checked, f.disabled, f.options ? [...f.options].map(o => [o.value, o.text, o.disabled]) : 0];
  const submits = form && (el.matches('input, select, textarea') || el.matches('button, input[type=submit], input[type=image]'));
  return {tag: el.tagName.toLowerCase(), type: cut(el.type), name: cut(el.getAttribute('aria-label') || el.innerText || el.name || ''),
          link: link ? cut(link.href) : '', form: submits ? cut(el.getAttribute('formaction') ? el.formAction : of('action')) : '',
          // What the reviewer can't see but the action would send or use: hidden values, how a form is sent, a choice's value.
          sends: [form ? [of('action'), of('method'), of('enctype'), of('target'), [...of('elements')].map(field)] : 0,
                  el.matches('input, select, textarea, button') ? field(el) : 0,
                  [...el.attributes].filter(a => !['class', 'style'].includes(a.name)).map(a => [a.name, a.value]),
                  [...document.querySelectorAll('input[type=hidden]')].map(field)],
          editable: el.isContentEditable || el.matches('textarea, input'), options: el.matches('select')};
}"""


class Problem(Exception):
    """Something the AI or a person should read. `code`: refused | gone | changed | busy | invalid | uncertain | failed | unsafe
    (a stored secret would have gone somewhere it may not) | denied (the site didn't accept the sign-in), or held, when the run's page waits for approval (the text is then the hold's id, for Athena only)."""

    def __init__(self, text: str, code: str = "failed"):
        super().__init__(text)
        self.code = code


@dataclass
class Limits:
    contexts: int = 4
    idle: float = 180
    lifetime: float = 600
    held: float = 1800
    navigation: float = 20
    action: float = 10
    whole: float = 45
    signin: float = 85  # several pages, and up to half a minute for a fresh code
    page_bytes: int = 25 * MB
    image_bytes: int = 5 * MB
    text: int = 15000
    height: int = 6000


@dataclass(frozen=True)
class Sent:
    url: str
    page: bool  # it opened a page
    secret: bool  # it carried the password or code
    name: bool  # it carried the login's user name


@dataclass
class Session:
    run: str
    policy: Policy
    proxy: PolicyProxy
    context: BrowserContext
    page: Page
    opened: float
    used: float
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    document: int = 0
    console: deque[dict[str, str]] = field(default_factory=lambda: deque(maxlen=100))
    network: deque[dict[str, Any]] = field(default_factory=lambda: deque(maxlen=150))
    notes: list[str] = field(default_factory=list)
    hold: str = ""
    fingerprint: str = ""
    element: ElementHandle | None = None
    held_at: float = 0
    detached: bool = False
    closed: bool = False
    closing: asyncio.Task[None] | None = None
    pending: int = 0  # requests not answered yet
    status: int = 0  # what the page itself was answered with
    sends: list[Sent] = field(default_factory=list)  # what a page with a stored secret sent to the login's sites
    leaks: list[str] = field(default_factory=list)  # sites a secret was stopped from going to
    guarded: Sites | None = None
    who: re.Pattern[str] | None = None  # finds the user name typed here


def shown(headers: dict[str, str]) -> dict[str, str]:
    """Headers without cookies, sign-ins or anything else that looks like a credential."""
    return {n: v[:200] for n, v in list(headers.items())[:40] if not NOT_SHOWN.search(n)}


def cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + f"\n… (cut: {len(text) - limit} more characters)"


def reason(e: Exception) -> str:
    """The first line of a Playwright error, without its call log."""
    line = str(e).split("\n")[0]
    return re.sub(r"^\w+\.\w+: ", "", line)[:300]


class Sessions:
    def __init__(self, *, limits: Limits | None = None, sandbox: bool = True, executable: str | None = None,
                 clock: Callable[[], float] = time.monotonic):
        self.limits, self.sandbox, self.executable, self.clock = limits or Limits(), sandbox, executable, clock
        self.runs: dict[str, Session] = {}
        self.holds: dict[str, Session] = {}
        self.secrets = Secrets(clock)
        self._opening = asyncio.Lock()
        self._playwright: Playwright | None = None
        self._browser: Browser | None = None
        self._deny: PolicyProxy | None = None
        self._background: set[asyncio.Task[Any]] = set()

    # ----- the browser --------------------------------------------------------------------------------------------

    async def version(self) -> str:
        async with self._opening:  # a test and a run may both find Chromium stopped: only one of them starts it
            return (await self.browser()).version

    async def browser(self) -> Browser:
        """The running Chromium, started if need be. Call it with `_opening` held."""
        if self._browser is not None and self._browser.is_connected():
            return self._browser
        if self._deny is None:  # whatever Chromium itself wants to fetch goes to a proxy that refuses everything
            self._deny = await PolicyProxy(None, max_bytes=0).start()
        if self._playwright is None:
            self._playwright = await async_playwright().start()
        try:
            self._browser = await self._playwright.chromium.launch(
                headless=True, chromium_sandbox=self.sandbox, executable_path=self.executable, args=SWITCHES,
                proxy={"server": self._deny.url}, timeout=30000)
        except PlaywrightError as e:
            log.error("Chromium didn't start: %s", e)
            hint = (" Its sandbox may not be allowed on this server: see docs/DEPLOYMENT.md (browser)." if self.sandbox else "")
            raise Problem("the browser didn't start." + hint) from e
        return self._browser

    async def stop(self) -> None:
        async with self._opening:
            for s in self._all():
                await self._close(s)
            await self._stop_browser()
            if self._playwright is not None:
                await self._playwright.stop()
                self._playwright = None
            if self._deny is not None:
                await self._deny.close()
                self._deny = None

    async def _stop_browser(self) -> None:
        browser, self._browser = self._browser, None
        if browser is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(browser.close(), 10)

    def _all(self) -> list[Session]:
        return list({id(s): s for s in [*self.runs.values(), *self.holds.values()]}.values())

    async def sweep(self) -> None:
        """Close what has been idle, open or waiting for too long; stop Chromium when nothing is open."""
        at = self.clock()
        self.secrets.sweep()
        for s in self._all():
            if s.lock.locked():
                continue
            old = at - s.held_at > self.limits.held if s.hold else (
                at - s.used > self.limits.idle or at - s.opened > self.limits.lifetime)
            if old:
                await self._close(s)
        await self._stop_if_empty()

    async def _stop_if_empty(self) -> None:
        """Stop Chromium when nothing is open, and never while a page is being opened."""
        async with self._opening:
            if not self.runs and not self.holds:
                await self._stop_browser()

    async def _close(self, s: Session) -> None:
        """Close a page for good. It goes on when the step that asked is cancelled (its time ran out), so nothing stays open."""
        if s.closing is None:
            s.closed = True
            if self.runs.get(s.run) is s:
                del self.runs[s.run]
            self.holds.pop(s.hold, None)
            s.closing = asyncio.create_task(self._shut(s))
        await asyncio.shield(s.closing)

    async def _shut(self, s: Session) -> None:
        await s.proxy.close()  # first, so nothing the page still wants to send goes out
        try:
            await asyncio.wait_for(s.context.close(), 10)
        except Exception:  # noqa: BLE001 - a context that won't close takes the browser with it
            if self._browser is not None and self._browser.is_connected():
                log.warning("a browser context didn't close")
                self._later(self._stop_if_empty())  # on its own: `stop` waits for this close while it holds the lock

    async def _open(self, run: str, policy: Policy) -> Session:
        async with self._opening:
            there = self.runs.get(run)
            if there is not None:  # another step of this run opened it while this one waited
                if there.policy != policy:
                    raise Problem("another step of this run just opened a page under other rules. Try again.", "busy")
                return there
            if len(self._all()) >= self.limits.contexts:
                raise Problem("every browser page is in use right now. Try again in a few minutes.", "busy")
            browser = await self.browser()
            proxy = await PolicyProxy(policy, max_bytes=self.limits.page_bytes).start()
            context: BrowserContext | None = None
            try:
                context = await browser.new_context(
                    proxy={"server": proxy.url}, service_workers="block", accept_downloads=False, viewport={"width": 1280, "height": 800},
                    ignore_https_errors=False, permissions=[])
                await context.add_init_script(NO_DIRECT)
                context.set_default_timeout(self.limits.action * 1000)
                context.set_default_navigation_timeout(self.limits.navigation * 1000)
                page = await context.new_page()
            except BaseException:
                await proxy.close()
                if context is not None:
                    self._later(context.close())
                raise
            now = self.clock()
            s = self.runs[run] = Session(run, policy, proxy, context, page, now, now)
        self._listen(s)
        return s

    def _listen(self, s: Session) -> None:
        def on_page(page: Page) -> None:
            async def close() -> None:
                with contextlib.suppress(Exception):
                    await page.wait_for_load_state("commit", timeout=2000)  # its address is only known once it opens
                s.notes.append(f"The page tried to open another window ({self.secrets.clean(page.url, 300)}); it was closed.")
                with contextlib.suppress(Exception):
                    await page.close()

            if page is not s.page:
                self._later(close())

        def on_navigated(frame: Any) -> None:
            if frame == s.page.main_frame:
                s.document += 1

        def sent(url: str, text: str, opens: bool = False) -> None:
            if s.guarded is not None and len(s.sends) < 5000 and on_sites(url, s.guarded):
                s.sends.append(Sent(url.split("?")[0], opens, self.secrets.shows(text), s.who is not None and bool(s.who.search(text))))

        def on_socket(ws: Any) -> None:
            ws.on("framesent", lambda data: sent(ws.url, (data if isinstance(data, str) else data.decode("utf-8", "replace"))[:100_000]))

        def on_request(r: Request) -> None:
            s.pending += 1
            opens = r.is_navigation_request()
            if s.guarded is not None:
                body = (r.post_data_buffer or b"")[:100_000].decode("utf-8", "replace")
                sent(r.url, "\n".join([r.url[:20_000], body, *r.headers.values()]), opens)
            if not r.url.startswith(("data:", "blob:")):
                s.network.append({"id": id(r), "method": r.method, "url": self.secrets.clean(r.url, 1000), "type": r.resource_type,
                                  "request_headers": self._shown(r.headers)})

        def on_response(r: Response) -> None:
            with contextlib.suppress(PlaywrightError):  # a window that just opened has no frame yet
                if r.request.is_navigation_request() and r.frame == s.page.main_frame:
                    s.status = r.status
            for row in reversed(s.network):
                if row["id"] == id(r.request):
                    row.update(status=r.status, response_headers=self._shown(r.headers))
                    return

        def on_done(r: Request) -> None:
            s.pending -= 1

        def on_failed(r: Request) -> None:
            s.pending -= 1
            for row in reversed(s.network):
                if row["id"] == id(r):
                    row["failed"] = str(r.failure or "failed")[:200]
                    return

        s.context.on("page", on_page)
        s.context.on("request", on_request)
        s.context.on("response", on_response)
        s.context.on("requestfinished", on_done)
        s.context.on("requestfailed", on_failed)
        s.page.on("framenavigated", on_navigated)
        s.page.on("websocket", on_socket)
        s.page.on("console", lambda m: s.console.append({"type": m.type, "text": self.secrets.clean(m.text, 1000)}))
        s.page.on("pageerror", lambda e: s.console.append({"type": "exception", "text": self.secrets.clean(str(e), 1000)}))
        s.page.on("dialog", lambda d: self._later(self._dismiss(s, d)))
        s.page.on("download", lambda d: s.notes.append("The page tried to download a file; downloads are off."))

    def _shown(self, headers: dict[str, str]) -> dict[str, str]:
        return shown({n: self.secrets.clean(v, 200) for n, v in headers.items()})

    def _later(self, work: Awaitable[Any]) -> None:
        task = asyncio.ensure_future(work)
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    async def _dismiss(self, s: Session, dialog: Any) -> None:
        s.notes.append(f"The page showed a {dialog.type} box, which was dismissed: {self.secrets.clean(dialog.message, 300)}")
        with contextlib.suppress(Exception):
            await dialog.dismiss()

    # ----- one step at a time -------------------------------------------------------------------------------------

    @contextlib.asynccontextmanager
    async def _using(self, s: Session, *, held: bool = False, whole: float | None = None) -> AsyncIterator[Session]:
        """One step on a page: no other step runs on it meanwhile, and a page that hangs is closed. `held`: the approved
        action's own step; any other one finds a page set aside while it waited its turn closed to it."""
        async with s.lock:
            if s.closed:
                raise Problem("that page is no longer open", "gone")
            if not held:
                self._not_held(s)
            s.used = self.clock()
            s.notes.clear()
            try:
                async with asyncio.timeout(whole or self.limits.whole):
                    yield s
            except TimeoutError as e:
                await self._close(s)
                raise Problem("the page stopped responding, so it was closed") from e
            except PlaywrightError as e:
                if s.page.is_closed():
                    await self._close(s)
                    raise Problem("the page crashed or closed itself", "gone") from e
                raise Problem(self.secrets.clean(reason(e))) from e
            finally:
                s.used = self.clock()

    def same_rules(self, policy: Policy, *, run: str = "", hold: str = "") -> None:
        """A picture or a click belongs to a case: the page must have been opened under that case's rules, as they are now."""
        s = self.holds.get(hold) if hold else self.runs.get(run)
        if s is not None and s.policy != policy:
            raise Problem("this page was opened under other rules than the case's (its product or the allowed sites differ), so nothing "
                          "was done. Open it again with browser_navigate and the case_id.", "changed")

    def _get(self, run: str) -> Session:
        s = self.runs.get(run)
        if s is None:
            raise Problem("no page is open. Open one with browser_navigate first.", "gone")
        self._not_held(s)
        return s

    @staticmethod
    def _not_held(s: Session) -> None:
        """A page that waits for approval stays exactly as it is: Athena sets it aside or gives it back first."""
        if s.hold:
            raise Problem(s.hold, "held")

    async def _settle(self, s: Session) -> None:
        """Give the page a moment to finish loading, then make sure it is still an ordinary web page."""
        with contextlib.suppress(PlaywrightError):
            await s.page.wait_for_load_state("load", timeout=5000)
        await asyncio.sleep(0.2)
        if s.page.url != "about:blank" and not s.page.url.startswith(("http://", "https://")):
            await s.page.goto("about:blank")
            raise Problem("the page went to an address that isn't http or https, so it was closed", "refused")
        if s.proxy.over:
            raise Problem(f"the page is larger than {self.limits.page_bytes // MB} MB, so loading stopped", "refused")

    @staticmethod
    def _page_blocked(s: Session) -> dict[str, str] | None:
        """The refusal behind the page itself, if the address it ended at was refused (not just something it loads)."""
        parts = urlsplit(s.page.url)
        where = f"{parts.hostname}:{parts.port or 80}"
        return next((b for b in s.proxy.blocked if parts.scheme == "http" and b["target"] == where), None)

    async def _snapshot(self, s: Session) -> str:
        return self.secrets.clean(await s.page.aria_snapshot(mode="ai"))  # it reads out what fields hold, password fields too

    async def _state(self, s: Session, *, snapshot: bool = True) -> dict[str, Any]:
        out: dict[str, Any] = {"url": s.page.url, "title": self.secrets.clean(await s.page.title(), 300)}
        if snapshot:
            out["snapshot"] = cut(await self._snapshot(s), self.limits.text)
        if s.notes:
            out["notes"] = s.notes[:10]
        if s.proxy.blocked:
            out["blocked"] = list({(b["target"], b["reason"]): b for b in s.proxy.blocked}.values())[-10:]
        return out

    async def navigate(self, run: str, url: str, policy: Policy, only: tuple[str, ...] = ()) -> dict[str, Any]:
        """`only`: the sites of the login this run used. A page of that run reaches no other, wherever the site sends it."""
        try:
            check_url(url)
        except Refused as e:
            raise Problem(str(e), "refused") from e
        s = self.runs.get(run)
        if s is not None:
            self._not_held(s)
        if s is not None and s.policy != policy:  # another product's rules: a page opened under the old ones stays behind
            await self._leave(s)
            s = None
        if s is None:
            s = await self._open(run, policy)
        if only:
            s.proxy.confine(only)
        async with self._using(s):
            s.proxy.reset()
            s.proxy.blocked.clear()
            s.console.clear()
            s.network.clear()
            status = None
            try:
                answer = await s.page.goto(url, wait_until="domcontentloaded")
                status = answer.status if answer else None
            except PlaywrightError as e:
                if s.page.is_closed():
                    raise
                blocked = s.proxy.blocked[-1] if s.proxy.blocked else None
                await self._close(s)  # Chromium shows its own error page a moment later, which would break into the next step
                if "Download is starting" in str(e):
                    raise Problem("that address is a file download; downloads are off", "refused") from e
                raise Problem(f"{blocked['target']}: {blocked['reason']}" if blocked else reason(e), "refused" if blocked else "failed") from e
            blocked = self._page_blocked(s)
            if blocked:  # plain http: the proxy's own answer took the page's place
                await self._close(s)
                raise Problem(f"{blocked['target']}: {blocked['reason']}", "refused")
            await self._settle(s)
            return {"status": status, **await self._state(s)}

    async def sign_in(self, run: str, raw: Any, policy: Policy) -> dict[str, Any]:
        """Open the login's own page in a fresh context and sign in there. A sign-in that fails leaves no page behind."""
        try:
            login = Login.of(raw, policy)
            login.sites.check(login.url, "the sign-in page")
            check_url(login.url)
        except (SignInProblem, Refused) as e:
            raise Problem(str(e), getattr(e, "code", "refused")) from None
        s = self.runs.get(run)
        if s is not None:
            self._not_held(s)
            await self._leave(s)
        self.secrets.add(login.password)
        s = await self._open(run, policy)
        done = False
        try:
            async with self._using(s, whole=self.limits.signin):
                await self._guard(s, login.sites)
                try:
                    await s.page.goto(login.url, wait_until="domcontentloaded")
                except PlaywrightError as e:
                    blocked = s.proxy.blocked[-1] if s.proxy.blocked else None
                    raise Problem(f"{blocked['target']}: {blocked['reason']}" if blocked else reason(e), "refused" if blocked else "failed") from None
                if blocked := self._page_blocked(s):
                    raise Problem(f"{blocked['target']}: {blocked['reason']}", "refused")
                await self._settle(s)
                work = SignIn(s, login, self.secrets)
                try:
                    await work.run()
                except SignInProblem as e:
                    away = list(dict.fromkeys(b["target"].rpartition(":")[0] or b["target"] for b in s.proxy.blocked))[:3]
                    hint = f". The page also wanted to load something from {', '.join(away)}, which isn't allowed" if away and e.code != "unsafe" else ""
                    raise Problem(str(e) + hint, e.code) from None
                await self._settle(s)
                try:  # the last step may have been answered only now
                    work.stayed_inside()
                except SignInProblem as e:
                    raise Problem(str(e), e.code) from None
                state = {**await self._state(s), "code_step": work.code_step, "signed_in": work.sure}
                done = True
                return state
        finally:
            if not done:
                await self._close(s)

    async def _guard(self, s: Session, sites: Sites) -> None:
        """Watch what this page sends from now on. A page takes the secrets of one login's sites, never of two."""
        if s.guarded is None:
            s.guarded = sites
            await keep_inside(s, sites, self.secrets)
        elif s.guarded != sites:
            raise Problem("this page is already used with another login. Open a new one first.", "unsafe")

    async def snapshot(self, run: str) -> dict[str, Any]:
        async with self._using(self._get(run)) as s:
            await self._settle(s)
            return await self._state(s)

    async def _no_secret_shows(self, s: Session, *, cover: bool = False) -> None:
        """Refuse a picture while a secret typed on this page can be read on it. One that sits in a field is covered instead
        (`cover`), so the next field of a sign-in can still be shown to the reviewer."""
        if s.guarded is None:  # no secret was typed here
            return

        async def look(frame: Any) -> None:
            for again in (cover, False):
                try:
                    got = await frame.evaluate(SHOWN)
                except PlaywrightError:
                    return  # the frame just went away
                bare = [n for n, (value, covered) in enumerate(got["fields"]) if not covered and self.secrets.shows(str(value))]
                if not self.secrets.shows(got["text"]) and not bare:
                    return
                if again and bare:
                    await frame.evaluate(COVER, bare)
            raise Problem("a stored secret shows on this page, so no picture was taken", "refused")

        try:
            async with asyncio.timeout(5):
                await asyncio.gather(*(look(f) for f in s.page.frames))
        except TimeoutError:
            raise Problem("part of this page couldn't be checked for a stored secret, so no picture was taken", "refused") from None

    async def _image(self, s: Session, full_page: bool = False) -> bytes:
        """A picture of the page. There is none while a secret we typed can be read on it; password fields show dots by themselves."""
        await self._no_secret_shows(s, cover=True)
        clip = None
        if full_page:
            height = await s.page.evaluate("() => Math.max(document.documentElement.scrollHeight, document.body?.scrollHeight || 0)")
            height = height if isinstance(height, (int, float)) and height > 0 else 800
            clip = {"x": 0, "y": 0, "width": 1280, "height": min(max(int(height), 800), self.limits.height)}
        png = await s.page.screenshot(type="png", full_page=full_page, clip=clip, animations="disabled", scale="css")  # type: ignore[arg-type]
        if len(png) > self.limits.image_bytes and full_page:
            png = await s.page.screenshot(type="png", animations="disabled", scale="css")
        if len(png) > self.limits.image_bytes:
            raise Problem("the screenshot is too large")
        await self._no_secret_shows(s)  # it may have appeared while the picture was taken
        return png

    async def screenshot(self, run: str, full_page: bool) -> tuple[dict[str, Any], bytes]:
        async with self._using(self._get(run)) as s:
            await self._settle(s)
            return await self._state(s, snapshot=False), await self._image(s, full_page)

    async def wait_for(self, run: str, text: str, gone: str, seconds: float) -> dict[str, Any]:
        async with self._using(self._get(run)) as s:
            limit = max(0.0, min(seconds or self.limits.action, self.limits.action))
            try:
                if text:
                    await s.page.get_by_text(text).first.wait_for(state="visible", timeout=max(limit, 0.1) * 1000)
                if gone:
                    await s.page.get_by_text(gone).first.wait_for(state="hidden", timeout=max(limit, 0.1) * 1000)
            except PlaywrightError as e:
                if s.page.is_closed():
                    raise
                raise Problem(f"waited {limit:g} seconds and the text " + ("didn't appear" if text else "didn't go away")) from e
            if not text and not gone:
                await asyncio.sleep(limit)
            await self._settle(s)
            return await self._state(s)

    async def console(self, run: str) -> dict[str, Any]:
        async with self._using(self._get(run)) as s:
            return {**await self._state(s, snapshot=False), "messages": list(s.console)}

    async def network(self, run: str) -> dict[str, Any]:
        async with self._using(self._get(run)) as s:
            return {**await self._state(s, snapshot=False), "requests": [{k: v for k, v in r.items() if k != "id"} for r in s.network]}

    async def close(self, run: str) -> dict[str, Any]:
        """Close a run's page. One set aside for a draft has left the run and stays open for the reviewer."""
        s = self.runs.get(run)
        if s is not None:
            self._not_held(s)
            await self._leave(s)
        return {"closed": s is not None}

    async def _leave(self, s: Session) -> None:
        """Close a run's page once the step on it is done, unless that step set it aside for approval."""
        async with s.lock:
            self._not_held(s)
            await self._close(s)

    # ----- a click that waits for approval ------------------------------------------------------------------------

    async def _fingerprint(self, s: Session, about: dict[str, Any]) -> tuple[str, str]:
        """What the reviewer is shown, as one hash: the document, its address, everything on it, and the element with
        where it leads. Any difference later means the page is no longer the one they decided on."""
        snapshot = await self._snapshot(s)
        whole = json.dumps([s.document, s.page.url, await s.page.title(), snapshot, about], sort_keys=True)
        return hashlib.sha256(self.secrets.clean(whole).encode()).hexdigest(), snapshot

    async def prepare(self, run: str, ref: str, action: str, secret: dict[str, Any] | None = None) -> tuple[dict[str, Any], bytes]:
        """Find the element, describe it and keep the page as it is until someone decides."""
        if not REF.match(ref or ""):
            raise Problem("that isn't an element reference from the page's snapshot (like e12)", "invalid")
        self._room_to_hold()
        async with self._using(self._get(run)) as s:
            await self._settle(s)
            try:
                element = await s.page.get_by_ref(ref).element_handle(timeout=2000)
            except PlaywrightError as e:
                raise Problem(f"there is no element {ref} on the page now. Take a new snapshot.", "invalid") from e
            try:  # the picture shows what is on the screen, and the reviewer has to see the element and what is around it
                await element.scroll_into_view_if_needed(timeout=2000)
            except PlaywrightError as e:
                raise Problem(f"{ref} can't be brought into view, so nobody could check it. It may be hidden or still moving.", "invalid") from e
            await self._settle(s)
            about = await element.evaluate(DESCRIBE)
            self._fits(action, about, secret)
            if secret:
                await self._may_type(s, element, secret)
            before, _ = await self._fingerprint(s, about)
            image = await self._image(s)
            about = await element.evaluate(DESCRIBE)
            fingerprint, snapshot = await self._fingerprint(s, about)
            if fingerprint != before:  # the picture may show the page as it was a moment ago
                raise Problem("the page was still changing while its picture was taken, so nobody was asked. Wait a moment, take a "
                              "new snapshot and try again.", "changed")
            self._room_to_hold()
            state = await self._state(s, snapshot=False)  # before the page is set aside: a step that fails here holds nothing
            line = next((x.strip(" -:") for x in snapshot.split("\n") if f"[ref={ref}]" in x), "")
            s.hold, s.fingerprint, s.element, s.held_at = "hold_" + secrets.token_urlsafe(16), fingerprint, element, self.clock()
            self.holds[s.hold] = s
            return {**state, "hold": s.hold, "fingerprint": fingerprint, "goes_to": about["link"] or about["form"],
                    "element": re.sub(r"\s*\[(ref|cursor|active)[^\]]*\]", "", line)[:200] or f"{about['tag']} \"{about['name'][:100]}\""}, image

    def _room_to_hold(self) -> None:
        if len(self.holds) >= max(1, self.limits.contexts - 1):
            raise Problem("too many pages are waiting for approval. Someone needs to decide on those first.", "busy")

    @staticmethod
    def _fits(action: str, about: dict[str, Any], secret: dict[str, Any] | None = None) -> None:
        if action not in ("click", "type", "select"):
            raise Problem("unknown action", "invalid")
        if about["type"] == "file":
            raise Problem("files can't be uploaded from here", "refused")
        if action == "type" and about["type"] == "password" and not secret:
            raise Problem("nothing can be typed into a password field, except a stored login's password", "refused")
        if action == "type" and not about["editable"]:
            raise Problem("that element doesn't take text", "invalid")
        if action == "select" and not about["options"]:
            raise Problem("that element isn't a list to choose from", "invalid")

    @staticmethod
    async def _may_type(s: Session, element: ElementHandle, secret: dict[str, Any]) -> Sites:
        """The checks for one secret in one field (signin.py). Raises when it may not go there."""
        try:
            sites = Sites.of(secret.get("domains"), s.policy)
            await sites.check_field(element, str(secret.get("kind") or ""))
        except SignInProblem as e:
            raise Problem(str(e), e.code) from None
        return sites

    def _forget(self, s: Session) -> None:
        self.holds.pop(s.hold, None)
        s.hold, s.fingerprint, s.element, s.detached = "", "", None, False

    async def detach(self, hold: str) -> dict[str, Any]:
        """The run goes on while this page waits: it leaves the run, whose next page is a new one."""
        s = self.holds.get(hold)
        if s is None:
            return {"detached": False}
        s.detached = True
        if self.runs.get(s.run) is s:
            del self.runs[s.run]
        return {"detached": True}

    async def release(self, hold: str) -> dict[str, Any]:
        """Nobody will approve this one. A page still in its run goes back to it; a set-aside one closes."""
        s = self.holds.get(hold)
        if s is None:
            return {"released": False}
        async with s.lock:
            if s.detached:
                await self._close(s)
            elif not s.closed and s.hold == hold:
                self._forget(s)
        return {"released": True}

    def waiting(self) -> list[dict[str, Any]]:
        at = self.clock()
        return [{"hold": h, "seconds": int(at - s.held_at)} for h, s in self.holds.items()]

    async def act(self, hold: str, fingerprint: str, action: str, text: str, submit: bool, values: list[str],
                  secret: dict[str, Any] | None = None) -> tuple[dict[str, Any], bytes | None]:
        """Do the approved thing, on the page it was approved for, or not at all."""
        s = self.holds.get(hold)
        gone = "the page this was approved for is no longer open, so nothing was done. Ask Athena to open it again."
        if s is None:
            raise Problem(gone, "gone")
        done = False
        try:
            async with self._using(s, held=True):
                element = s.element
                if s.hold != hold or element is None:
                    raise Problem(gone, "gone")
                try:
                    if not await element.evaluate("el => el.isConnected"):
                        raise Problem("the element is gone")
                    about = await element.evaluate(DESCRIBE)
                    self._fits(action, about, secret)
                    now, _ = await self._fingerprint(s, about)
                except (Problem, PlaywrightError):
                    now = ""
                if not secrets.compare_digest(now, fingerprint) or not secrets.compare_digest(s.fingerprint, fingerprint):
                    raise Problem("the page changed after the approval was asked for, so nothing was done. Ask Athena to look again.", "changed")
                sites = await self._may_type(s, element, secret) if secret else None
                s.hold, s.fingerprint, s.element = "", "", None
                self.holds.pop(hold, None)  # used up: an approval works once
                if sites is not None and (secret or {}).get("kind") != "username":  # a user name is no secret
                    self.secrets.add(text)
                    await self._guard(s, sites)
                    s.proxy.confine(sites.domains, tls_only=not sites.plain_http)
                s.proxy.reset()
                s.proxy.blocked.clear()
                done = True
                if action == "click":
                    await element.click(timeout=self.limits.action * 1000)
                elif action == "type":
                    try:
                        await element.fill(text)
                    except PlaywrightError as e:
                        if secret:  # its text quotes what was being typed
                            raise Problem("the field couldn't be filled in") from None
                        raise e
                    if submit:
                        await element.press("Enter")
                else:
                    await element.select_option(values)
                await self._settle(s)
                if s.leaks:
                    raise Problem(f"the page tried to send a secret to {s.leaks[0]}, which isn't one of this login's allowed sites. That was stopped", "unsafe")
                state = await self._state(s)
                with contextlib.suppress(PlaywrightError, Problem):
                    return state, await self._image(s)
                return state, None
        except Problem as e:
            if done and e.code not in ("refused", "unsafe"):
                raise Problem(f"the {action} was started but it isn't certain it finished: {e}. Check before trying again.", "uncertain") from e
            raise
        finally:
            if s.detached:
                await self._close(s)
            elif not done and s.hold == hold:
                self._forget(s)
