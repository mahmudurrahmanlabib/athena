"""Signing in to a site with a login Athena keeps (issue #49, phase 2), without the secrets ever coming back.

Athena sends the login with one call. Here it is typed into the site's own sign-in form and nowhere else: before every
password or code, the frame it sits in, the frames around that one, and the address its form sends to must all be on the
login's own list of sites, over https. From then on the page's proxy reaches those sites only, whatever the page tries.
Whatever was typed is taken out of everything this service answers."""

from __future__ import annotations

import asyncio
import re
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote_plus, urlsplit

from playwright.async_api import ElementHandle, Frame, Route
from playwright.async_api import Error as PlaywrightError

from .netguard import Policy, allowed_site
from .scrub import MIN_SECRET, Secrets, pattern_of

if TYPE_CHECKING:
    from .sessions import Session

CODE_STEP = 30  # seconds one code is good for
CODE_LEFT = 3  # a code about to expire waits for the next one
STAGES = 6  # a sign-in with more pages than this isn't one we know
KINDS = ("password", "code", "username")

FIELD = """el => {
  const cut = v => String(v == null ? '' : v).slice(0, 200);
  const form = el.form || el.closest('form');
  const of = name => Object.getOwnPropertyDescriptor(HTMLFormElement.prototype, name).get.call(form);
  const buttons = form ? [...form.querySelectorAll('button, input[type=submit], input[type=image]'), ...of('elements')] : [];
  return {tag: el.tagName.toLowerCase(), type: cut(el.type).toLowerCase(), name: cut(el.name), id: cut(el.id),
          auto: cut(el.getAttribute('autocomplete')).toLowerCase(), role: cut(el.getAttribute('role')).toLowerCase(),
          words: [el.getAttribute('aria-label'), el.placeholder, ...[...(el.labels || [])].map(l => l.innerText)].map(cut).join(' '),
          others: [...(form || document).querySelectorAll('input:not([type=hidden]):not([type=checkbox]):not([type=radio]):not([type=submit])'
            + ':not([type=button]):not([type=image]):not([type=reset]), textarea, select')]
            .filter(o => o !== el && o.maxLength !== 1 && o.getClientRects().length).length,
          off: el.disabled || el.readOnly, one: el.maxLength === 1, form: !!form,
          sends: form ? [of('action'), ...buttons.filter(b => b.hasAttribute('formaction')).map(b => b.formAction)].map(cut) : []};
}"""
BUTTON = """el => { const form = el.form || el.closest('form');
  return form ? form.querySelector('button:not([type=button]):not([type=reset]), input[type=submit], input[type=image]') : null; }"""
# Everything a picture could show as text, open shadow roots included, and the fields apart: [what it holds, whether it is covered].
# What a password field holds isn't readable there.
_FIELDS = """const fields = [], texts = [];
  const walk = root => { for (const el of root.querySelectorAll('*')) {
    if (el.matches('input:not([type=password]):not([type=hidden]), textarea')) fields.push(el);
    if (el.shadowRoot) { texts.push(...[...el.shadowRoot.children].map(c => c.innerText || '')); walk(el.shadowRoot); } } };
  walk(document); """
SHOWN = "() => { " + _FIELDS + """return {text: [document.body ? document.body.innerText : '', ...texts].join('\\n'),
  fields: fields.map(el => [el.value, getComputedStyle(el).webkitTextSecurity !== 'none'])}; }"""
COVER = "which => { " + _FIELDS + "for (const i of which) fields[i]?.style.setProperty('-webkit-text-security', 'disc', 'important'); }"
# A way to sign out: 2 when it can be seen, 1 when it is only in the page (a closed menu), 0 when there is none.
SIGN_OUT = """() => { const found = [...document.querySelectorAll('a[href], button, [role=button], [role=menuitem], input[type=submit], form[action]')].filter(el =>
  /\\b(log|sign)[ _-]?(out|off)\\b/i.test([el.textContent.slice(0, 200), el.value, el.getAttribute('href'), el.getAttribute('action'), el.getAttribute('aria-label')].join(' ')));
  return found.some(el => el.checkVisibility({visibilityProperty: true}) && el.getClientRects().length) ? 2 : found.length ? 1 : 0; }"""
# The page after the form says that the login itself went wrong. Other bad news ("2 invalid licences") is not about it.
TURNED_AWAY = """() => { const text = document.body ? document.body.innerText : '';
  return text.length < 1500 && [
    /\\b(invalid|incorrect|wrong|unknown)\\b.{0,40}\\b(password|credentials|log.?in|user.?name|e-?mail)\\b/i,
    /\\b(password|credentials|log.?in|user.?name|e-?mail)\\b.{0,40}\\b(invalid|incorrect|wrong|not recogni[sz]ed|(do|does)(n.t| not) match)\\b/i,
    /\\b(log.?in|sign.?in|authentication) failed\\b/i, /\\baccount (is|was|has been) (\\w+ )?locked\\b/i, /\\btoo many (\\w+ )?(attempts|log.?ins|sign.?ins|tries)\\b/i
  ].some(x => x.test(text)); }"""

_SEARCH = re.compile(r"search|^q$|^query$", re.I)
_USER = re.compile(r"user|e-?mail|log-?in|account|identifier|\bphone\b", re.I)
_CODE = re.compile(r"(?<![a-z])t?otp|otp(?![a-z])|otp.?(?:code|token|input|field)|2fa|mfa|two.?factor|one.?time|verification|verify.?code|auth\w*.?code|security.?code|login.?code|pass.?code|\d.?digit", re.I)
_SURE_CODE = re.compile(r"(?:verif\w*|authenticat\w*|security|two.?factor|one.?time|2fa|mfa|otp|log.?in|access).{0,3}(?:code|token|pin)\b|\d.?digit"
                        r"|^(?:t?otp|mfa|2fa)\b", re.I)
_NOT_CODE = re.compile(r"zip|postal|country|promo|coupon|voucher|area.?code", re.I)
_GO = re.compile(r"^\s*(sign.?in|log.?in|continue|next|verify|submit|confirm)\b", re.I)


class SignInProblem(Exception):
    """`code`: unsafe (a check refused, nothing was typed there) | denied (the site said no) | failed."""

    def __init__(self, text: str, code: str = "failed"):
        super().__init__(text)
        self.code = code


# ----- where a secret may be typed ---------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Sites:
    """The sites a login's secrets may be typed into and sent to."""

    domains: tuple[str, ...]
    plain_http: bool = False  # only where private addresses are allowed, for a site inside the network

    @classmethod
    def of(cls, domains: Any, policy: Policy) -> Sites:
        listed = tuple(str(d).strip().lower().rstrip(".") for d in domains or [] if str(d).strip())
        if not listed:
            raise SignInProblem("this login has no allowed sites", "unsafe")
        return cls(listed, policy.allow_private)

    def check(self, url: str, what: str, so: str = "nothing was typed") -> None:
        try:
            parts = urlsplit(url)
            host = (parts.hostname or "").rstrip(".")
        except ValueError:
            parts, host = urlsplit(""), ""
        if parts.scheme not in ("http", "https") or not host:
            raise SignInProblem(f"{what} has no web address of its own, so {so}", "unsafe")
        if not allowed_site(host, Policy(domains=(self.domains,))):
            raise SignInProblem(f"{what} is on {host[:100]}, which isn't one of this login's allowed sites, so {so}", "unsafe")
        if parts.scheme != "https" and not self.plain_http:
            raise SignInProblem(f"{what} is on {host[:100]} without https, so {so}", "unsafe")

    async def check_field(self, el: ElementHandle, kind: str) -> None:
        """Just before a secret is typed: the right kind of field, in the right place, in a form that sends to the right
        place. The handle belongs to one document, so a frame that moves on afterwards takes the field with it."""
        at: Frame | None = await el.owner_frame()
        if at is None:
            raise SignInProblem("the field is no longer on the page", "failed")
        while at is not None:
            self.check(at.url, "the page" if at.parent_frame is None else "the frame with the field")
            at = at.parent_frame
        about = await el.evaluate(FIELD)
        found = "" if about["off"] else kind_of(about)
        if found != kind and not (kind == "code" and found == "digit"):
            raise SignInProblem(f"that isn't a {kind} field, so nothing was typed", "unsafe")
        for url in about["sends"]:
            self.check(url, "the address the form sends to")


def kind_of(about: dict[str, Any]) -> str:
    """password | new (a new password) | code | digit (one box of a code) | username | "" (none of ours)."""
    words = " ".join((about["name"], about["id"], about["words"]))
    if about["tag"] != "input" or about["type"] == "search" or about["role"] == "searchbox" or _SEARCH.search(about["name"]):
        return ""
    auto = about["auto"].split()
    if about["type"] in ("text", "tel", "number", "password") and "current-password" not in auto:
        if about["one"]:
            return "digit"
        if "one-time-code" in auto or (_CODE.search(words) or about["name"].lower() == "code") and not _NOT_CODE.search(words):
            return "code"
    if about["type"] == "password":
        return "new" if "new-password" in auto else "password"
    if about["type"] == "email" or (about["type"] in ("text", "tel") and ({"username", "email"} & set(auto) or _USER.search(words))):
        return "username"
    return ""


def place(url: str) -> tuple[str, ...]:
    """The page an address shows, whatever its query. Some sites keep the page behind the #."""
    parts = urlsplit(url)
    return parts.scheme, parts.netloc, parts.path, parts.fragment


def on_sites(url: str, sites: Sites) -> bool:
    try:
        return allowed_site((urlsplit(url).hostname or "").rstrip("."), Policy(domains=(sites.domains,)))
    except ValueError:
        return False


async def keep_inside(s: Session, sites: Sites, secrets: Secrets) -> None:
    """Notice a page that tries to send a secret to another site. The proxy already lets nothing through there once a secret is
    typed (`PolicyProxy.confine`); this says which site it was, so a person can look into it."""
    async def look(route: Route) -> None:
        r = route.request
        host = (urlsplit(r.url).hostname or "").rstrip(".")
        if not allowed_site(host, Policy(domains=(sites.domains,))):
            sent = (r.post_data_buffer or b"")[:1_000_000].decode("utf-8", "replace")
            if any(secrets.shows(x) for x in (r.url, unquote_plus(r.url), sent, unquote_plus(sent))):
                s.leaks.append(host[:100])
                await route.abort("blockedbyclient")
                return
        await route.fallback()

    await s.context.route("**/*", look)


# ----- the sign-in itself ------------------------------------------------------------------------------------------------


@dataclass
class Login:
    url: str
    username: str
    password: str
    sites: Sites
    codes: dict[int, str] = field(default_factory=dict)  # time step -> code; steps already used are left out
    wants_code: bool = False

    @classmethod
    def of(cls, raw: Any, policy: Policy) -> Login:
        data = raw if isinstance(raw, dict) else {}
        url, password = str(data.get("url") or ""), str(data.get("password") or "")
        if not url or len(password) < MIN_SECRET:
            raise SignInProblem("the login isn't complete", "failed")
        return cls(url, str(data.get("username") or ""), password, Sites.of(data.get("domains"), policy),
                   {int(step): str(code) for step, code in data.get("codes") or []}, bool(data.get("codes")))


@dataclass
class Found:
    kind: str
    el: ElementHandle
    frame: Frame
    key: str
    off: bool = False  # there, but switched off, as while the site checks what was sent
    sure: bool = True  # a code field that says so, not one that only looks like it
    to: str = ""  # where its form sends to
    alone: bool = True  # nothing else to fill in beside it: a page that only wants a code


class SignIn:
    def __init__(self, s: Session, login: Login, secrets: Secrets, *, clock: Callable[[], float] = time.time, patience: float = 15):
        self.s, self.login, self.secrets, self.clock, self.patience = s, login, secrets, clock, patience
        self.typed: dict[str, str] = {}  # what was typed -> the field it went into
        self.form = ""  # the page the password was typed on
        self.way_out = 0  # whether that page had a way to sign out already (SIGN_OUT)
        self.asked_at: set[tuple[str, ...]] = set()  # the pages that asked for the user name or the password
        self.user_to = ""  # where the form with the user name sent to
        self.sure = False  # whether the page at the end shows that somebody is signed in
        self.code_step = 0
        self.waiting = 0  # requests that were open before the form was sent, such as a page's own long wait

    async def fields(self) -> list[Found]:
        async def of(frame: Frame) -> list[Found]:
            out = []
            for el in (await frame.query_selector_all("input"))[:60]:
                about = await el.evaluate(FIELD)
                kind = kind_of(about)
                if kind and await el.is_visible():
                    out.append(Found(kind, el, frame, f"{kind}:{about['name']}:{about['id']}", about["off"],
                                     bool(_SURE_CODE.search(f"{about['name']} {about['id']} {about['words']}") or _SURE_CODE.search(about["words"])),
                                     (about["sends"] or [""])[0].split("?")[0],
                                     not about["others"] or "one-time-code" in about["auto"].split()))
            return out

        # A frame that went elsewhere while it was read, or never loads, has nothing now: the next look sees what it became.
        read = await asyncio.gather(*(asyncio.wait_for(of(f), 3) for f in self.s.page.frames[:20]), return_exceptions=True)
        for got in read:
            if isinstance(got, BaseException) and not isinstance(got, (PlaywrightError, TimeoutError)):
                raise got
        return [f for got in read if isinstance(got, list) for f in got]

    async def _sign_out(self) -> int:
        try:
            return int(await asyncio.wait_for(self.s.page.evaluate(SIGN_OUT), 3))
        except (PlaywrightError, TimeoutError):
            return 0

    async def _next(self, found: list[Found]) -> tuple[str, list[Found]] | None:
        """What to do with what the page asks for now. None: it asks for nothing we have."""
        by = {k: [f for f in found if f.kind == k and not f.off] for k in ("password", "new", "code", "digit", "username")}
        if len(by["digit"]) >= 6 and not by["code"]:
            by["code"] = by["digit"]
        if "password" in self.typed:
            return await self._after(by)
        if by["password"]:
            if len(by["password"]) > 1:
                raise SignInProblem("the page has more than one password field, so it isn't clear which one signs in")
            return "password", by["password"]
        if by["new"]:
            raise SignInProblem("the site asks for a new password. A person has to set it first, then save it here", "denied" if self.typed else "failed")
        if by["username"] and not self.typed:
            return "username", by["username"][:1]
        return None

    async def _after(self, by: dict[str, list[Found]]) -> tuple[str, list[Found]] | None:
        """The same once the password is in. The page may be the site asking again, or one behind the sign-in with forms of its
        own. A way to sign out that wasn't there before speaks for the second, but never while the same page asks again."""
        if not any(by.values()):
            return None
        way_out, moved = await self._sign_out(), place(self.s.page.url) != place(self.form)
        inside = way_out > self.way_out
        same = [f for f in by["password"] if f.key == self.typed["password"]]
        if same and not (moved and inside and way_out == 2) or by["password"] and not moved and not inside:
            raise SignInProblem("the site still asks for the password, so it didn't accept the user name or password", "denied")
        if by["new"] and not inside:
            raise SignInProblem("the site asks for a new password. A person has to set it first, then save it here", "denied")
        if "code" in self.typed:
            if any(f.key == self.typed["code"] for f in by["code"]):
                raise SignInProblem("the site still asks for the code, so it didn't accept it", "denied")
        elif by["code"] and (by["code"][0].alone or by["code"][0].sure and not way_out):
            return "code", by["code"]  # else it may belong to a form of the site's own, which must not be sent
        name = self.typed.get("username")
        if not inside and any(f.key == name and (place(self.s.page.url) in self.asked_at or f.to == self.user_to) for f in by["username"]):
            raise SignInProblem("the site asks for the user name again, so it didn't accept the user name or password", "denied")
        return None

    async def _finish(self) -> None:
        """Nothing more is asked. Say whether the page shows that somebody is signed in, or that the site turned the login away.
        When it shows neither, `sure` stays off: the page is handed on as it is and the login's refusals stay as they were."""
        if any(f.kind == "code" and (f.sure or f.alone) or f.key == self.typed["password"] for f in await self.fields()):
            return  # it may still want something
        self.sure = await self._sign_out() > self.way_out
        if self.sure:
            return
        try:
            away = await asyncio.wait_for(self.s.page.evaluate(TURNED_AWAY), 3)
        except (PlaywrightError, TimeoutError):
            away = False
        if away or self.s.status in (400, 401, 403, 422, 429):
            raise SignInProblem("the page after the sign-in form says it didn't work", "denied")

    async def run(self) -> None:
        for _ in range(STAGES):
            step = await self._ask()
            if step is None:
                await self._finish()
                return
            what, targets = step
            before = await self._look()
            self.waiting, first = self.s.pending, len(self.s.sends)
            if what == "password":
                last = await self._password(targets[0])
            elif what == "code":
                last = await self._code(targets)
            else:
                last = await self._username(targets[0])
            await self._send(last, before, first)
            self.stayed_inside()
            if self.s.leaks:
                raise SignInProblem(f"the page tried to send a secret to {self.s.leaks[0]}, which isn't one of this login's allowed sites. "
                                    "That was stopped", "unsafe")
        raise SignInProblem("the sign-in has more steps than Athena knows")

    def stayed_inside(self) -> None:
        """A site may answer the form with a redirect. One to another site never got there (the proxy), and isn't a sign-in."""
        if self.s.page.url.startswith(("http://", "https://")):
            self.login.sites.check(self.s.page.url, "the page the sign-in was sent on to", "that was stopped")
        elif self.s.proxy.blocked:
            raise SignInProblem(f"the site sent the sign-in on to {self.s.proxy.blocked[-1]['target'][:100]}, which isn't one of this login's "
                                "allowed sites, so that was stopped", "unsafe")
        else:
            raise SignInProblem("the page after the sign-in form didn't open")

    async def _ask(self) -> tuple[str, list[Found]] | None:
        """The next field to fill, waiting for a page that builds its form with a script. None: signed in."""
        start = quiet = self.s_clock()
        after, seen = "password" in self.typed, None
        while True:
            found, refused, step = await self.fields(), None, None
            try:
                step = await self._next(found)
            except SignInProblem as e:
                if not after or e.code != "denied":
                    raise
                refused = e  # unless the page is only on its way to the next one
            if step is not None:
                return step
            at, look = self.s_clock(), (self.s.document, self.s.page.url, sorted(f.key for f in found))
            checking = after and any(f.off and f.kind in ("password", "code", "digit") for f in found)
            if checking or look != seen or after and self.s.pending > self.waiting:
                quiet, seen = at, look  # the site is still at it: a form that went away or is switched off isn't an answer yet
            if at - quiet >= (3 if refused else 2 if after else 10) or at - start >= 12:
                break
            await asyncio.sleep(0.25)
        if refused:
            raise refused
        if after:
            if checking:  # counted as a refusal: nobody knows, and trying again and again could lock the account
                raise SignInProblem("the site didn't answer the sign-in in time", "denied")
            return None
        if self.typed:
            raise SignInProblem("the site didn't ask for a password after the user name", "denied")
        raise SignInProblem("there is no sign-in form on that page")

    @staticmethod
    def s_clock() -> float:
        return time.monotonic()

    async def _fill(self, el: ElementHandle, kind: str, value: str) -> None:
        try:
            await self.login.sites.check_field(el, kind)
            if kind != "username":
                self.s.proxy.confine(self.login.sites.domains, tls_only=not self.login.sites.plain_http)
            await el.fill(value)
        except PlaywrightError:  # its text quotes what was being typed
            raise SignInProblem(f"the {kind} field couldn't be filled in") from None

    async def _username(self, f: Found) -> Found:
        if not self.login.username:
            raise SignInProblem("the site asks for a user name and this login has none")
        await self._fill(f.el, "username", self.login.username)
        self.typed["username"], self.user_to = f.key, f.to
        self.asked_at.add(place(self.s.page.url))
        self.s.who = pattern_of(self.login.username)
        return f

    async def _password(self, f: Found) -> Found:
        if "username" not in self.typed:
            same = "(el, other) => (el.form || el.closest('form')) === (other.form || other.closest('form'))"
            for u in await self.fields():
                if u.kind == "username" and not u.off and u.frame == f.frame and await u.el.evaluate(same, f.el):
                    await self._username(u)
                    break
        self.typed["password"], self.form, self.way_out = f.key, self.s.page.url, await self._sign_out()
        self.asked_at.add(place(self.form))
        self.s.status = 0  # from here on, what the site answers to the sign-in
        await self._fill(f.el, "password", self.login.password)
        return f

    async def _code(self, targets: list[Found]) -> Found:
        if not self.login.wants_code:
            raise SignInProblem("the site asks for a code and this login has no two-factor key")
        code = await self._current_code()
        self.secrets.add(code)
        self.typed["code"] = targets[0].key
        if targets[0].kind != "digit":
            await self._fill(targets[0].el, "code", code)
            return targets[0]
        for f, digit in zip(targets, code, strict=False):  # one box per digit
            await self._fill(f.el, "code", digit)
        return targets[min(len(targets), len(code)) - 1]

    async def _current_code(self) -> str:
        """A code the site hasn't seen from us yet, with a few seconds left to send it."""
        for _ in range(int(CODE_STEP * 1.5 * 2)):
            now = self.clock()
            step, left = int(now // CODE_STEP), CODE_STEP - now % CODE_STEP
            if step in self.login.codes and left > CODE_LEFT:
                self.code_step = step
                return self.login.codes[step]
            await asyncio.sleep(0.5)
        raise SignInProblem("no code was ready in time. The clocks of Athena's server and the browser's may differ")

    async def _look(self) -> tuple[Any, ...]:
        return self.s.document, self.s.page.url, tuple(sorted(f.key for f in await self.fields()))

    async def _send(self, f: Found, before: tuple[Any, ...], first: int) -> None:
        """Press Enter in the field, or the form's own button when Enter does nothing, and wait for the page to answer."""
        kind = "code" if f.kind == "digit" else f.kind
        filled = len(self.s.sends)

        def sent() -> bool:
            """Whether the form went out: it opened a page, or something carried the secret, or the user name after Enter (a site may
            scramble the password first). The page's other traffic must not keep the button from being pressed."""
            return any(x.page or x.secret or n >= filled and x.name for n, x in enumerate(self.s.sends) if n >= first)

        def quiet_page() -> bool:
            """Whether the page sent nothing at all since, but what it sends all the time."""
            known = Counter(x.url for x in self.s.sends)
            return all(known[x.url] >= 3 for x in self.s.sends[first:])

        try:
            await self.login.sites.check_field(f.el, kind)  # again: the page's script has run since the field was filled
            await f.el.press("Enter")
        except PlaywrightError:
            pass  # some forms send themselves once the last character is typed
        start, clicked, quiet = self.s_clock(), False, self.s_clock()
        while self.s_clock() - start < self.patience:
            await asyncio.sleep(0.25)
            if await self._look() != before:
                return await self._loaded()
            if self.s.pending > self.waiting:
                quiet = self.s_clock()
            if not clicked and not sent() and self.s_clock() - start > 1.5:
                clicked, quiet = True, self.s_clock()
                await self._press_button(f, kind)
            elif self.s_clock() - quiet > 4:  # it answered, and still shows the same form
                break
        if not sent():  # unless nothing went out at all, the site may have had the password, and trying again could lock the account
            raise SignInProblem("the form couldn't be sent: neither Enter nor its button did anything", "failed" if quiet_page() else "denied")
        await self._loaded()

    async def _loaded(self) -> None:
        with_load = self.s.page.wait_for_load_state("networkidle", timeout=4000)
        try:
            await with_load
        except PlaywrightError:
            pass

    async def _press_button(self, f: Found, kind: str) -> None:
        try:
            await self.login.sites.check_field(f.el, kind)
            button = (await f.el.evaluate_handle(BUTTON)).as_element()
            if button is None:
                named = f.frame.get_by_role("button", name=_GO)
                button = await named.first.element_handle(timeout=1000) if await named.count() else None
            if button is not None:
                await button.click(timeout=3000)
        except PlaywrightError:
            pass  # the page moved on by itself
