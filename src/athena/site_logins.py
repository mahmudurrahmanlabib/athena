"""Site logins (issue #49, phase 2): accounts Athena's browser may sign in with, kept so that no AI ever sees a password.

Admins manage them in Settings → Site logins. A run names a login (`browser_login`, or `{{secret:NAME.password}}` in
`browser_type`); the browser service gets the secrets from here and types them itself, only on the login's own sites.

Who may use one: everyone's logins, any run; a product's, only work on that product; a person's own, only that person, the
team it is shared with and Admins, in their own chats. Athena's work on her own never uses a person's login.
"""

from __future__ import annotations

import base64
import binascii
import re
from collections.abc import Callable, Collection
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, quote, quote_plus, unquote, urlsplit

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from . import totp
from .accounts import AccountError
from .browser import parse_domains, site_allowed
from .db import Database, Product, now
from .db_site_logins import SiteLogin
from .redact import MIN_KNOWN, remember
from .secretbox import SecretBox, SecretBoxError

if TYPE_CHECKING:
    from .access import Access
    from .identity import Principal

MIN_PASSWORD = MIN_KNOWN  # shorter can't be told apart from ordinary text, so it couldn't be kept out of what the AI reads
MAX_REFUSALS = 3
CODES_AHEAD = 5  # two and a half minutes of codes: a sign-in is over by then
SHOWN_MASK = "••••"
PARTS = ("password", "code", "username")
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,59}")
_REFERENCE = re.compile(r"\{\{\s*secret:\s*([^{}]{1,90}?)\s*\}\}")


def reference(text: str) -> tuple[str, str] | None:
    """`{{secret:NAME.password}}` as (login name, part). None: the text names no secret. Raises ValueError for anything else
    that looks like one: a secret is typed alone or not at all."""
    if "{{" not in text or "secret:" not in text:
        return None
    found = _REFERENCE.fullmatch(text.strip())
    name, _, part = found[1].rpartition(".") if found else ("", "", "")
    if not name or part not in PARTS:
        raise ValueError("a stored secret is typed alone, as {{secret:NAME.password}}, {{secret:NAME.code}} or {{secret:NAME.username}}")
    return name, part


def clean_seed(raw: str) -> str:
    """A two-factor key as a site shows it (with spaces), or the otpauth:// address behind its QR code. Raises AccountError."""
    text = raw.strip()
    if text.lower().startswith("otpauth://"):
        parts = urlsplit(text)
        given = {k.lower(): v[0] for k, v in parse_qs(parts.query).items()}
        usual = (given.get("digits", "6"), given.get("period", "30"), given.get("algorithm", "SHA1").upper().replace("-", ""))
        if unquote(parts.netloc).lower() != "totp" or usual != ("6", "30", "SHA1"):
            raise AccountError("only the usual two-factor codes work: 6 digits, a new one every 30 seconds")
        text = given.get("secret", "")
    text = re.sub(r"[\s-]", "", text).upper().rstrip("=")
    try:
        if len(base64.b32decode(text + "=" * (-len(text) % 8))) < 10:
            raise ValueError
    except (binascii.Error, ValueError):
        raise AccountError("that isn't a two-factor key. Paste the setup key the site shows (letters A–Z and digits 2–7), not a 6-digit code") from None
    return text


def _remember(secrets: dict[str, str]) -> None:
    """Every log line and tool result loses these from now on, also as they look in an address or a header."""
    for value in secrets.values():
        remember(value, quote(value, safe=""), quote_plus(value), quote_plus(value, safe="*"), quote(value, safe="!$&'()*+,/:;=?@[]\\^`{|}"), base64.b64encode(value.encode()).decode().rstrip("="))


class SiteLogins:
    def __init__(self, db: Database, org_id: str, box: SecretBox, *, private_ok: Callable[[], bool] = lambda: False):
        self.db, self.org_id, self.box = db, org_id, box
        self.private_ok = private_ok  # diagnostics_allow_private_targets: a site inside the network may be plain http

    # ----- reading -------------------------------------------------------------------------------------------------

    def all(self) -> list[SiteLogin]:
        with self.db.session() as s:
            return list(s.scalars(select(SiteLogin).where(SiteLogin.org_id == self.org_id).order_by(SiteLogin.key)))

    def get(self, login_id: str) -> SiteLogin:
        with self.db.session() as s:
            row = s.get(SiteLogin, login_id)
        if row is None or row.org_id != self.org_id:
            raise AccountError("no such site login")
        return row

    def secrets(self, row: SiteLogin) -> dict[str, str]:
        """The password and the two-factor key, for the browser service only. Never for output."""
        found = {k: str(v) for k, v in self.box.decrypt_json(row.secrets).items() if v}
        _remember(found)
        return found

    def remember_all(self) -> None:
        """At start: what a customer pastes or an error quotes is hidden before the first sign-in too."""
        for row in self.all():
            try:
                self.secrets(row)
            except SecretBoxError:
                continue  # the server key changed: the settings page says so

    def public(self, row: SiteLogin) -> dict[str, Any]:
        """A login as the settings page and the API show it: never any part of its secrets, whatever the caller's role."""
        try:
            secrets, readable = self.secrets(row), True
        except SecretBoxError:
            secrets, readable = {}, False
        return {"id": row.id, "name": row.name, "login_url": row.login_url, "username": row.username, "password": SHOWN_MASK if secrets.get("password") else "",
                "two_factor": bool(secrets.get("totp")), "allowed_domains": list(row.allowed_domains or []), "owner_user_id": row.owner_user_id,
                "shared_with_team_id": row.shared_with_team_id, "product_id": row.product_id, "paused": row.refusals >= MAX_REFUSALS,
                "readable": readable, "last_used_at": row.last_used_at.isoformat() + "Z" if row.last_used_at else None,
                "last_problem": row.last_problem}

    @staticmethod
    def may_use(row: SiteLogin, person: Principal | None, *, own_work: bool, products: Collection[str], access: Access | None,
                allows: Callable[[str], bool]) -> bool:
        """Whether a run may sign in with this login. `own_work`: Athena's own runs (proactive, approved, voice), which nobody
        drives. `products`: what the run is about; `allows`: whether the person may see work on a product."""
        if row.owner_user_id:
            if own_work or person is None:
                return False
            if person.role == "admin" or person.id == row.owner_user_id:
                return True
            return bool(row.shared_with_team_id) and access is not None and row.shared_with_team_id in {t.id for t in access.teams_of(person.id)}
        if row.product_id:
            if products and row.product_id not in products:
                return False
            return bool(products) if own_work else allows(row.product_id)
        return True

    # ----- changing (Admins) -----------------------------------------------------------------------------------------

    def _clean(self, values: dict[str, Any], row: SiteLogin | None, *, people: Collection[str], teams: Collection[str]) -> tuple[dict[str, Any], dict[str, str]]:
        """The fields and the secrets as they are stored. Raises AccountError with what to fix."""
        def text(key: str, now_is: str = "") -> str:
            return str(values.get(key) or "").strip() if key in values else now_is

        name = " ".join(text("name", row.name if row else "").split())
        if not _NAME.fullmatch(name):
            raise AccountError("give the site a short name: letters, digits, spaces, dots, - and _")
        url = text("login_url", row.login_url if row else "")
        try:
            parts = urlsplit(url)
            host = (parts.hostname or "").rstrip(".")
            _ = parts.port
        except ValueError:
            parts, host = urlsplit(""), ""
        if not host or parts.scheme not in ("http", "https") or re.search(r"[\x00-\x20\\]", url) or len(url) > 2000:
            raise AccountError("the sign-in page's address starts with https://")
        if parts.username is not None or parts.password is not None:
            raise AccountError("leave the user name and password out of the address: they have their own fields")
        if parts.scheme != "https" and not self.private_ok():
            raise AccountError("the sign-in page needs https: over http anyone on the way could read the password")
        try:
            domains = parse_domains(values["allowed_domains"]) if "allowed_domains" in values else list(row.allowed_domains) if row else []
        except ValueError as e:
            raise AccountError(str(e)) from None
        domains = domains or [host]
        if wide := next((d for d in domains if d.startswith("*.") and "." not in d[2:]), None):
            raise AccountError(f"{wide} is far too wide: name the site, such as *.example.com")
        if not site_allowed(host, domains):
            raise AccountError(f"{host}, the sign-in page's own site, has to be on the list of allowed sites")
        owner, team, product = (text(k, getattr(row, k) or "" if row else "") for k in ("owner_user_id", "shared_with_team_id", "product_id"))
        if owner and product:
            raise AccountError("a login is for one person or for one product, not both")
        if team and not owner:
            raise AccountError("only a person's own login is shared with a team")
        if owner and owner not in people:
            raise AccountError(f"unknown account: {owner[:100]}")
        if team and team not in teams:
            raise AccountError("no such team")
        if product:
            with self.db.session() as s:
                if s.get(Product, product) is None:
                    raise AccountError("no such product")
        secrets = self.box.decrypt_json(row.secrets) if row and not str(values.get("password") or "").strip() else {}
        if row and not secrets:
            try:
                secrets = self.box.decrypt_json(row.secrets)
            except SecretBoxError:
                secrets = {}  # a new password replaces what can't be read any more
        password = str(values.get("password") or "")
        if password and not password.startswith(SHOWN_MASK):  # empty, or the mask sent back: the stored one stays
            if len(password.strip()) < MIN_PASSWORD or len(password) > 500:
                raise AccountError(f"a password has at least {MIN_PASSWORD} characters, or Athena couldn't keep it out of what the AI reads")
            secrets["password"] = password
        if not secrets.get("password"):
            raise AccountError("enter the password")
        seed = str(values.get("totp") or "").strip()
        if values.get("clear_totp") is True:
            secrets.pop("totp", None)
        elif seed and not seed.startswith(SHOWN_MASK):
            secrets["totp"] = clean_seed(seed)
        username = text("username", row.username if row else "")
        if len(username) > 300:
            raise AccountError("that user name is too long")
        return ({"name": name, "key": name.lower(), "login_url": url, "username": username, "allowed_domains": domains, "owner_user_id": owner or None,
                 "shared_with_team_id": team or None, "product_id": product or None}, secrets)

    def save(self, values: dict[str, Any], *, by: str, login_id: str | None = None, people: Collection[str] = (), teams: Collection[str] = ()) -> SiteLogin:
        """Add a login, or change one. A password or two-factor key left out stays as it is."""
        unknown = set(values) - {"name", "login_url", "username", "password", "totp", "clear_totp", "allowed_domains", "owner_user_id",
                                 "shared_with_team_id", "product_id"}
        if unknown:
            raise AccountError(f"a site login has no setting {', '.join(sorted(unknown))[:200]}")
        row = self.get(login_id) if login_id else None
        fields, secrets = self._clean(values, row, people=people, teams=teams)
        before = {} if row is None else {k: getattr(row, k) for k in fields}
        changed = sorted(k for k in fields if k != "key" and before.get(k) != fields[k])
        entered = [k for k in ("password", "totp") if str(values.get(k) or "").strip() and not str(values[k]).startswith(SHOWN_MASK)]
        try:
            with self.db.session() as s:
                if login_id:
                    row = s.get(SiteLogin, login_id)
                    if row is None:
                        raise AccountError("no such site login")
                else:
                    row = SiteLogin(org_id=self.org_id, created_by=by)
                    s.add(row)
                for k, v in fields.items():
                    setattr(row, k, v)
                row.secrets = self.box.encrypt_json(secrets)
                row.refusals, row.last_problem = 0, ""
                if "totp" in entered or values.get("clear_totp") is True:
                    row.code_step = 0
                s.flush()
                saved = row.id
        except IntegrityError:
            raise AccountError(f"there is already a site login called “{fields['name']}”") from None
        _remember(secrets)
        self.db.audit(self.org_id, by, "site_login.updated" if login_id else "site_login.created", login_id=saved, site=fields["name"],
                      changed=[*changed, *(f"{k} (new value)" for k in entered), *(["two-factor removed"] if values.get("clear_totp") is True else [])])
        return self.get(saved)

    def delete(self, login_id: str, *, by: str) -> None:
        row = self.get(login_id)
        with self.db.session() as s:
            s.delete(s.get(SiteLogin, login_id))
        self.db.audit(self.org_id, by, "site_login.deleted", login_id=login_id, site=row.name)

    # ----- signing in ------------------------------------------------------------------------------------------------

    def codes(self, row: SiteLogin, seed: str) -> list[list[Any]]:
        """The codes for the next minutes, each with its time step, without any this login has used. The key itself stays here."""
        if not seed:
            return []
        first = max(totp.counter(), self.get(row.id).code_step + 1)
        return [[n, totp.code_at(seed, n)] for n in range(first, totp.counter() + CODES_AHEAD)]

    def claim(self, login_id: str, step: int) -> None:
        """A code is about to be typed: no other run gets it. It says nothing yet about how the sign-in went."""
        with self.db.session() as s:
            row = s.get(SiteLogin, login_id)
            if row is not None:
                row.code_step = max(row.code_step, step)

    def used(self, login_id: str, *, step: int = 0, problem: str = "", refused: bool = False, sure: bool = True) -> None:
        """How a sign-in went. A few refusals in a row pause the login, so the site doesn't lock the account. `sure`: only a page
        that shows somebody is signed in clears them; one that shows neither changes nothing."""
        with self.db.session() as s:
            row = s.get(SiteLogin, login_id)
            if row is None:
                return
            row.last_used_at, row.last_problem = now(), problem[:500]
            row.code_step = max(row.code_step, step)
            row.refusals = row.refusals + 1 if refused else row.refusals if problem or not sure else 0

    def rotate_key(self) -> int:
        """Encrypt every login under the first server key (`athena secret-key --rotate`)."""
        with self.db.session() as s:
            rows = list(s.scalars(select(SiteLogin).where(SiteLogin.org_id == self.org_id)))
            for row in rows:
                row.secrets = self.box.rotate(row.secrets)
            return len(rows)
