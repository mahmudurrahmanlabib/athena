"""Signing in to a site with a login Athena keeps (issue #49, phase 2), without the secrets ever coming back.

Athena sends the login with one call. Here it is typed into the site's own sign-in form and nowhere else: before every
password or code, the frame it sits in, the frames around that one, and the address its form sends to must all be on the
login's own list of sites, over https. Whatever was typed is then taken out of everything this service answers."""

from __future__ import annotations

import asyncio
import base64
import html
import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, quote_plus, unquote_plus, urlsplit

from playwright.async_api import ElementHandle, Frame, Route
from playwright.async_api import Error as PlaywrightError

from .netguard import Policy, allowed_site

if TYPE_CHECKING:
    from .sessions import Session

HIDDEN = "[hidden]"
MIN_SECRET = 4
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
          off: el.disabled || el.readOnly, one: el.maxLength === 1, form: !!form,
          sends: form ? [of('action'), ...buttons.filter(b => b.hasAttribute('formaction')).map(b => b.formAction)].map(cut) : []};
}"""
BUTTON = """el => { const form = el.form || el.closest('form');
  return form ? form.querySelector('button:not([type=button]):not([type=reset]), input[type=submit], input[type=image]') : null; }"""
# Everything a picture could show as text, open shadow roots included. What a password field holds isn't readable there.
SHOWN = """() => { const out = [];
  const walk = root => { for (const el of root.querySelectorAll('*')) {
    if (el.matches('input:not([type=password]):not([type=hidden]), textarea')) out.push(el.value);
    if (el.shadowRoot) { out.push(...[...el.shadowRoot.children].map(c => c.innerText || '')); walk(el.shadowRoot); } } };
  out.push(document.body ? document.body.innerText : ''); walk(document); return out.join('\\n'); }"""

_SEARCH = re.compile(r"search|^q$|^query$", re.I)
_USER = re.compile(r"user|e-?mail|log-?in|account|identifier|\bphone\b", re.I)
_CODE = re.compile(r"otp|2fa|mfa|two.?factor|one.?time|verif|auth\w*.?code|security.?code|login.?code|pass.?code|\d.?digit", re.I)
_NOT_CODE = re.compile(r"zip|postal|country|promo|coupon|voucher|area.?code", re.I)
_GO = re.compile(r"^\s*(sign.?in|log.?in|continue|next|verify|submit|confirm)\b", re.I)


class SignInProblem(Exception):
    """`code`: unsafe (a check refused, nothing was typed there) | denied (the site said no) | failed."""

    def __init__(self, text: str, code: str = "failed"):
        super().__init__(text)
        self.code = code


# ----- what was typed never comes back -----------------------------------------------------------------------------------


def forms_of(secret: str) -> set[str]:
    """The ways a secret can show up in a page, an address or a header: as it is, percent-encoded, escaped or base64."""
    encoded = {quote(secret, safe=""), quote(secret), quote(secret, safe="!'()*~"), quote_plus(secret), quote_plus(secret, safe="!'()*~")}
    out = {secret, " ".join(secret.split()), html.escape(secret), html.escape(secret, quote=False), json.dumps(secret)[1:-1],
           json.dumps(secret, ensure_ascii=False)[1:-1], *encoded, *(re.sub(r"%[0-9A-F]{2}", lambda m: m[0].lower(), x) for x in encoded)}
    raw = secret.encode()
    for before in range(3):  # base64 of a longer text that holds it, such as "user:password", at each of the three alignments
        coded = base64.b64encode(b"\0" * before + raw).decode().rstrip("=")
        core = coded[(0, 2, 3)[before]:len(coded) - (1 if (before + len(raw)) % 3 else 0)]
        if len(core) >= 5:
            out |= {core, core.replace("+", "-").replace("/", "_"), quote(core, safe="")}
    return {x for x in out if len(x) >= MIN_SECRET}


class Secrets:
    """What was typed into pages lately, to take out of every answer. Kept in memory only, longer than any page lives."""

    def __init__(self, clock: Callable[[], float], keep: float = 3600):
        self.clock, self.keep = clock, keep
        self._known: dict[str, tuple[float, set[str]]] = {}

    def add(self, secret: str) -> None:
        if len(secret.strip()) >= MIN_SECRET:
            self._known[secret] = (self.clock() + self.keep, forms_of(secret))

    def sweep(self) -> None:
        self._known = {s: row for s, row in self._known.items() if row[0] > self.clock()}

    def _forms(self) -> list[str]:
        return sorted({f for _, forms in self._known.values() for f in forms}, key=len, reverse=True)

    def clean(self, text: str) -> str:
        for f in self._forms():
            text = text.replace(f, HIDDEN)
        return text

    def clean_all(self, value: Any, skip: frozenset[str] = frozenset()) -> Any:
        """The same for a whole answer. `skip`: keys that hold no page text (a picture, a page's id)."""
        if not self._known:
            return value
        if isinstance(value, str):
            return self.clean(value)
        if isinstance(value, dict):
            return {k: v if k in skip else self.clean_all(v, skip) for k, v in value.items()}
        return [self.clean_all(v, skip) for v in value] if isinstance(value, list) else value

    def shows(self, text: str) -> bool:
        return self.clean(text) != text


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

    def check(self, url: str, what: str) -> None:
        try:
            parts = urlsplit(url)
            host = (parts.hostname or "").rstrip(".")
        except ValueError:
            parts, host = urlsplit(""), ""
        if parts.scheme not in ("http", "https") or not host:
            raise SignInProblem(f"{what} has no web address of its own, so nothing was typed", "unsafe")
        if not allowed_site(host, Policy(domains=(self.domains,))):
            raise SignInProblem(f"{what} is on {host[:100]}, which isn't one of this login's allowed sites, so nothing was typed", "unsafe")
        if parts.scheme != "https" and not self.plain_http:
            raise SignInProblem(f"{what} is on {host[:100]} without https, so nothing was typed", "unsafe")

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
        found = kind_of(about)
        if found != kind and not (kind == "code" and found == "digit"):
            raise SignInProblem(f"that isn't a {kind} field, so nothing was typed", "unsafe")
        for url in about["sends"]:
            self.check(url, "the address the form sends to")


def kind_of(about: dict[str, Any]) -> str:
    """password | new (a new password) | code | digit (one box of a code) | username | "" (none of ours)."""
    words = " ".join((about["name"], about["id"], about["words"]))
    if about["tag"] != "input" or about["off"] or about["type"] == "search" or about["role"] == "searchbox" or _SEARCH.search(about["name"]):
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


async def keep_inside(s: Session, sites: Sites, secrets: Secrets) -> None:
    """From now on no request of this page may carry a secret to another site: not in its address, not in what it sends."""
    async def look(route: Route) -> None:
        r = route.request
        host = (urlsplit(r.url).hostname or "").rstrip(".")
        if not allowed_site(host, Policy(domains=(sites.domains,))):
            sent = (r.post_data_buffer or b"").decode("utf-8", "replace")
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


class SignIn:
    def __init__(self, s: Session, login: Login, secrets: Secrets, *, clock: Callable[[], float] = time.time, patience: float = 15):
        self.s, self.login, self.secrets, self.clock, self.patience = s, login, secrets, clock, patience
        self.typed: set[str] = set()
        self.code_step = 0

    async def fields(self) -> list[Found]:
        out: list[Found] = []
        for frame in self.s.page.frames[:20]:
            try:
                for el in (await frame.query_selector_all("input"))[:60]:
                    about = await el.evaluate(FIELD)
                    kind = kind_of(about)
                    if kind and await el.is_visible():
                        out.append(Found(kind, el, frame, f"{kind}:{about['name']}:{about['id']}"))
            except PlaywrightError:
                continue  # the frame went elsewhere while it was read: the next look sees what it became
        return out

    def _next(self, found: list[Found]) -> tuple[str, list[Found]] | None:
        """What to do with what the page asks for now. None: it asks for nothing we have."""
        by = {k: [f for f in found if f.kind == k] for k in ("password", "new", "code", "digit", "username")}
        if len(by["digit"]) >= 6 and not by["code"]:
            by["code"] = by["digit"]
        if by["password"]:
            if "password" in self.typed:
                raise SignInProblem("the site still asks for the password, so it didn't accept the user name or password", "denied")
            if len(by["password"]) > 1:
                raise SignInProblem("the page has more than one password field, so it isn't clear which one signs in")
            return "password", by["password"]
        if by["new"]:
            raise SignInProblem("the site asks for a new password. A person has to set it first, then save it here", "denied" if self.typed else "failed")
        if by["code"] and "password" in self.typed:
            if "code" in self.typed:
                raise SignInProblem("the site still asks for the code, so it didn't accept it", "denied")
            return "code", by["code"]
        if by["username"] and not self.typed:
            return "username", by["username"][:1]
        return None

    async def run(self) -> None:
        for _ in range(STAGES):
            step = await self._ask()
            if step is None:
                return
            what, targets = step
            before = await self._look()
            asked = self.s.asked
            if what == "password":
                last = await self._password(targets[0])
            elif what == "code":
                last = await self._code(targets)
            else:
                last = await self._username(targets[0])
            await self._send(last, before, asked)
            if self.s.leaks:
                raise SignInProblem(f"the page tried to send a secret to {self.s.leaks[0]}, which isn't one of this login's allowed sites. "
                                    "That was stopped", "unsafe")
        raise SignInProblem("the sign-in has more steps than Athena knows")

    async def _ask(self) -> tuple[str, list[Found]] | None:
        """The next field to fill, waiting for a page that builds its form with a script. None: signed in."""
        until = self.s_clock() + (10 if "password" not in self.typed else 2)
        while True:
            step = self._next(await self.fields())
            if step is not None:
                return step
            if self.s_clock() >= until:
                break
            await asyncio.sleep(0.25)
        if "password" in self.typed:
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
            await el.fill(value)
        except PlaywrightError:  # its text quotes what was being typed
            raise SignInProblem(f"the {kind} field couldn't be filled in") from None

    async def _username(self, f: Found) -> Found:
        if not self.login.username:
            raise SignInProblem("the site asks for a user name and this login has none")
        await self._fill(f.el, "username", self.login.username)
        self.typed.add("username")
        return f

    async def _password(self, f: Found) -> Found:
        if "username" not in self.typed:
            same = "(el, other) => (el.form || el.closest('form')) === (other.form || other.closest('form'))"
            for u in await self.fields():
                if u.kind == "username" and u.frame == f.frame and await u.el.evaluate(same, f.el):
                    await self._username(u)
                    break
        self.typed.add("password")
        await self._fill(f.el, "password", self.login.password)
        return f

    async def _code(self, targets: list[Found]) -> Found:
        if not self.login.wants_code:
            raise SignInProblem("the site asks for a code and this login has no two-factor key")
        code = await self._current_code()
        self.secrets.add(code)
        self.typed.add("code")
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

    async def _send(self, f: Found, before: tuple[Any, ...], asked: int) -> None:
        """Press Enter in the field, or the form's own button when Enter does nothing, and wait for the page to answer."""
        kind = "code" if f.kind == "digit" else f.kind
        try:
            await self.login.sites.check_field(f.el, kind)  # again: the page's script has run since the field was filled
            await f.el.press("Enter")
        except PlaywrightError:
            pass  # some forms send themselves once the last character is typed
        start, clicked, quiet = self.s_clock(), False, self.s_clock()
        while self.s_clock() - start < self.patience:
            await asyncio.sleep(0.25)
            if await self._look() != before:
                break
            if self.s.pending > 0:
                quiet = self.s_clock()
            if not clicked and self.s.asked == asked and self.s_clock() - start > 1.5:
                clicked, quiet = True, self.s_clock()
                await self._press_button(f, kind)
            elif self.s_clock() - quiet > 4:  # it answered, and still shows the same form
                break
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
