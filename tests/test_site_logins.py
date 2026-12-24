"""Site logins (site_logins.py, web/site_logins.py) and `browser_login`: who may keep and use one, and that a password, a two-factor
key or a code never reaches the AI, the logs, the audit log or the API. The browser service is the stand-in of
test_browser_tools.py; the last test signs in to a small site with the real one when a browser is installed."""

from __future__ import annotations

import asyncio
import base64
import importlib
import json
import logging
import os
from typing import Any
from urllib.parse import quote

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from athena import totp
from athena.accounts import AccountError
from athena.autosend import evaluate
from athena.browser import _keeps_secrets, site_allowed
from athena.companions import wire
from athena.db import AgentRun, AuditEvent, Case, Draft, Product
from athena.db_site_logins import SiteLogin
from athena.dispatch import DispatchError
from athena.profile import update_profile
from athena.redact import redact
from athena.runtime import Athena
from athena.secretbox import SecretBox
from athena.site_logins import MAX_REFUSALS, SiteLogins, clean_seed, reference
from athena.web.app import create_app
from test_access import client_for, world  # noqa: F401 - world is a fixture
from test_browser_service import executable, site  # noqa: F401 - fixtures
from test_browser_signin import CODE, HOME, SEED, Bank, free_of
from test_browser_tools import ON, SECRET, Service, approve, ask, athena, draft_product, new_case, run_ctx, service, token  # noqa: F401 - fixtures

from conftest import FakeClient, make_config

PASSWORD = "obviously-fake pass+word/42"
BASE = {"name": "Hosting", "login_url": "https://app.example.com/login", "username": "sam", "password": PASSWORD, "totp": SEED}
PEOPLE = ("cto", "lead", "sam", "kim")


def signing(service: Service) -> list[dict[str, Any]]:  # noqa: F811
    """Teach the stand-in to sign in; returns the calls it gets."""
    calls: list[dict[str, Any]] = []

    def do(b: dict[str, Any]) -> httpx.Response:
        calls.append(b)
        service.pages[b["run"]] = b
        return service.page(code_step=b["login"]["codes"][0][0] if b["login"]["codes"] else 0)

    service.do_sign_in = do  # type: ignore[attr-defined]
    return calls


def add(athena: Athena, **changes: Any) -> SiteLogin:  # noqa: F811
    return athena.site_logins.save({**BASE, **changes}, by="cto", people=PEOPLE, teams=("team_1",))


def audits(athena: Athena) -> list[AuditEvent]:  # noqa: F811
    with athena.db.session() as s:
        return list(s.scalars(select(AuditEvent).order_by(AuditEvent.created_at)))


# ----- keeping one ---------------------------------------------------------------------------------------------------------


def test_the_secrets_are_encrypted_and_shown_masked(athena: Athena) -> None:  # noqa: F811
    row = add(athena)
    free_of(row.secrets, PASSWORD, SEED)
    shown = athena.site_logins.public(row)
    assert shown["password"] == "••••" and shown["two_factor"] is True and shown["allowed_domains"] == ["app.example.com"]
    short = athena.site_logins.public(add(athena, name="Short", password="hunter22"))
    assert short["password"] == "••••"
    free_of(json.dumps([shown, short]), PASSWORD, SEED, "hunter22")


@pytest.mark.parametrize(("change", "why"), [
    ({"name": ""}, "short name"), ({"name": "a{{b"}, "short name"), ({"login_url": "http://app.example.com"}, "https"),
    ({"login_url": "https://sam:pw12345@app.example.com"}, "leave the user name and password out"), ({"login_url": "javascript:alert(1)"}, "https://"),
    ({"password": ""}, "enter the password"), ({"password": "abc4567"}, "at least 8"), ({"totp": "123456"}, "not a 6-digit code"),
    ({"totp": "otpauth://totp/x?secret=JBSWY3DPEHPK3PXP&digits=8"}, "6 digits"), ({"totp": "otpauth://hotp/x?secret=JBSWY3DPEHPK3PXP"}, "6 digits"),
    ({"allowed_domains": "other.example.com"}, "has to be on the list"), ({"allowed_domains": "*.com, app.example.com"}, "far too wide"),
    ({"allowed_domains": "https://app.example.com"}, "isn't a site"), ({"owner_user_id": "nobody"}, "unknown account"),
    ({"owner_user_id": "sam", "product_id": "p"}, "not both"), ({"shared_with_team_id": "team_1"}, "person's own"),
    ({"owner_user_id": "sam", "shared_with_team_id": "x"}, "no such team"), ({"product_id": "x"}, "no such product"), ({"color": "red"}, "no setting color")])
def test_a_login_that_could_not_work_or_be_safe_is_refused(athena: Athena, change: dict[str, Any], why: str) -> None:  # noqa: F811
    with pytest.raises(AccountError) as e:
        add(athena, **change)
    assert why in str(e.value) and not athena.site_logins.all()


def test_a_name_is_used_once_whatever_its_capitals(athena: Athena) -> None:  # noqa: F811
    add(athena)
    with pytest.raises(AccountError, match="already a site login"):
        add(athena, name="HOSTING")


def test_a_change_keeps_the_secrets_it_doesnt_mention(athena: Athena) -> None:  # noqa: F811
    store, row = athena.site_logins, add(athena)
    for change in ({"username": "ann"}, {"password": "", "totp": ""}, {"password": "••••d/42", "totp": "••••"}):
        store.save(change, by="cto", login_id=row.id)
        assert store.secrets(store.get(row.id)) == {"password": PASSWORD, "totp": SEED}
    store.save({"password": "another fake one", "clear_totp": True}, by="cto", login_id=row.id)
    assert store.secrets(store.get(row.id)) == {"password": "another fake one"}
    said = json.dumps([a.detail for a in audits(athena)])
    assert "password (new value)" in said and "two-factor removed" in said
    free_of(said, PASSWORD, SEED, "another fake one")


def test_a_setup_key_is_read_as_sites_show_it() -> None:
    for typed in ("jbsw y3dp ehpk 3pxp", "JBSW-Y3DP-EHPK-3PXP", "otpauth://totp/Shop:sam?secret=JBSWY3DPEHPK3PXP&issuer=Shop&algorithm=SHA1&digits=6&period=30"):
        assert clean_seed(typed) == SEED


def test_the_server_key_can_be_rotated_and_a_lost_one_only_asks_for_the_password_again(athena: Athena) -> None:  # noqa: F811
    row, org = add(athena), athena.config.organization_id
    both = SiteLogins(athena.db, org, SecretBox(["n" * 40, "k" * 40]))
    assert both.rotate_key() == 1
    alone = SiteLogins(athena.db, org, SecretBox(["n" * 40]))
    assert alone.secrets(alone.get(row.id))["password"] == PASSWORD
    lost = SiteLogins(athena.db, org, SecretBox(["z" * 40]))
    assert lost.public(lost.get(row.id))["readable"] is False
    lost.remember_all()  # Athena still starts
    lost.save({"password": "typed once more"}, by="cto", login_id=row.id)
    assert lost.secrets(lost.get(row.id)) == {"password": "typed once more"}


def test_what_a_customer_pastes_is_hidden_from_the_start(athena: Athena) -> None:  # noqa: F811
    add(athena)
    from athena import redact as module

    module._KNOWN.clear()
    wire_again = Athena.__new__(Athena)
    wire_again.__dict__.update(athena.__dict__)
    wire_again.toolbox = type(athena.toolbox)(athena)
    wire(wire_again)
    basic = base64.b64encode(PASSWORD.encode()).decode()
    free_of(redact(f"it is {PASSWORD} or {quote(PASSWORD, safe='')} or {basic} and {SEED}"), PASSWORD, SEED)


def test_the_migration_is_safe_to_run_twice(athena: Athena) -> None:  # noqa: F811
    row = add(athena)
    importlib.import_module("athena.migrations.1703_site_logins").upgrade(athena.db.engine)
    assert athena.site_logins.get(row.id).name == "Hosting"


# ----- who may use one -----------------------------------------------------------------------------------------------------


async def names_for(athena: Athena, ctx: Any) -> str:  # noqa: F811
    return (await ask(athena, "browser_login", ctx, site="no such login")).content


async def test_a_run_uses_the_logins_that_fit_who_drives_it_and_what_it_is_about(world: Any) -> None:  # noqa: F811
    a, cases, products, teams = world
    a.config.features.update(ON)
    wire(a)
    for name, more in {"Everyone": {}, "Klasio site": {"product_id": products["klasio"]}, "Kims": {"owner_user_id": "kim"},
                       "Sams shared": {"owner_user_id": "sam", "shared_with_team_id": teams["klasio"]}}.items():
        a.site_logins.save({**BASE, "name": name, **more}, by="ada", people=("kim", "sam"), teams=tuple(teams.values()))
    own = {"own": {"Everyone"}, "klasio": {"Everyone", "Klasio site"}, "dokan": {"Everyone"}}
    for origin in ("proactive", "approved", "voice"):  # nobody drives these: never a person's own login
        for about, expected in own.items():
            said = await names_for(a, run_ctx(cases.get(about), origin=origin))
            assert {n for n in ("Everyone", "Klasio site", "Kims", "Sams shared") if n in said} == expected, (origin, about)
    chats = {"ada": {"Everyone", "Klasio site", "Kims", "Sams shared"}, "lou": {"Everyone", "Klasio site"}, "kim": {"Everyone", "Klasio site", "Kims", "Sams shared"},
             "sam": {"Everyone", "Sams shared"}}
    for person, expected in chats.items():
        said = await names_for(a, run_ctx(None, origin="web", operator=person))
        assert {n for n in ("Everyone", "Klasio site", "Kims", "Sams shared") if n in said} == expected, person
    refused = await ask(a, "browser_login", run_ctx(None, origin="web", operator="sam"), site="Kims")
    assert refused.is_error and "There is no site login “Kims”" in refused.content  # as if it didn't exist
    for ctx in (run_ctx(None, origin="web", operator="vic"), run_ctx(None, origin="slack"), run_ctx(cases["klasio"], origin="draft"),
                run_ctx(None, origin="onboarding")):  # a read-only person, nobody known, and runs a stranger's text steers
        out = await ask(a, "browser_login", ctx, site="Everyone")
        assert out.is_error and "Hosting" not in out.content and "You can use" not in out.content


def test_a_person_with_a_login_is_not_deleted_from_under_it(world: Any) -> None:  # noqa: F811
    a, *_ = world
    SiteLogins(a.db, a.config.organization_id, a.secret_box).save({**BASE, "owner_user_id": "kim"}, by="ada", people=("kim",))
    with pytest.raises(AccountError, match="owns the site login Hosting"):
        a.accounts.delete("kim", by="ada")


# ----- signing in ------------------------------------------------------------------------------------------------------------


async def test_signing_in_is_level_2_and_tells_the_ai_no_secret(athena: Athena, service: Service, caplog: pytest.LogCaptureFixture) -> None:  # noqa: F811
    row, calls, case_id = add(athena), signing(service), new_case(athena)
    assert athena.toolbox.tools["browser_login"].level == 2
    with caplog.at_level(logging.DEBUG):
        out = await ask(athena, "browser_login", run_ctx(case_id), site="hosting")
    said = json.loads(out.content)
    assert said["done"].startswith("Signed in to Hosting") and said["untrusted"] is True and "code_step" not in said
    sent = calls[0]["login"]
    assert (sent["password"], sent["username"], sent["domains"], len(sent["codes"])) == (PASSWORD, "sam", ["app.example.com"], 5)
    assert SEED not in json.dumps(calls)  # the key stays with Athena: only codes leave
    log = audits(athena)[-1]
    assert (log.action, log.case_id, log.detail["site"]) == ("browser.signed_in", case_id, "Hosting")
    free_of(out.content + caplog.text + json.dumps([a.detail for a in audits(athena)]), PASSWORD, SEED, *[c for _, c in sent["codes"]])
    assert athena.site_logins.get(row.id).last_problem == "" and athena.site_logins.get(row.id).last_used_at


async def test_a_code_is_never_offered_twice(athena: Athena, service: Service) -> None:  # noqa: F811
    add(athena)
    calls = signing(service)
    for run in ("run_000000000001", "run_000000000002"):
        assert not (await ask(athena, "browser_login", run_ctx(None, run), site="Hosting")).is_error
    first, second = ([step for step, _ in c["login"]["codes"]] for c in calls)
    assert first[0] < second[0] <= totp.counter() + 1


async def test_a_run_that_signed_in_opens_only_that_logins_sites(athena: Athena, service: Service) -> None:  # noqa: F811
    add(athena, allowed_domains="app.example.com, *.help.example.com")
    signing(service)
    ctx = run_ctx()
    assert not (await ask(athena, "browser_login", ctx, site="Hosting")).is_error
    for url in ("https://evil.example.net/?balance=100", "https://example.com/", "https://app.example.com.evil.net/", "https://app.example.com@evil.net/"):
        out = await ask(athena, "browser_navigate", ctx, url=url)
        assert out.is_error and "only opens *.help.example.com, app.example.com" in out.content
    assert not (await ask(athena, "browser_navigate", ctx, url="https://a.help.example.com/x")).is_error
    assert not (await ask(athena, "browser_navigate", run_ctx(None, "run_000000000009"), url="https://other.example.net/")).is_error
    await athena.browser.finish(ctx.run_id)
    assert ctx.run_id not in athena.browser.signed and ctx.run_id not in service.pages


async def test_a_login_the_site_keeps_refusing_is_paused(athena: Athena, service: Service) -> None:  # noqa: F811
    row, calls = add(athena, totp=""), signing(service)
    for n in range(MAX_REFUSALS):
        service.fail["sign_in"] = (502, "the page didn't load", "failed")  # not the password's fault: it doesn't count
        await ask(athena, "browser_login", run_ctx(), site="Hosting")
        service.fail["sign_in"] = (422, "the site didn't accept the password", "denied")
        assert "didn't accept" in (await ask(athena, "browser_login", run_ctx(), site="Hosting")).content
        assert athena.site_logins.get(row.id).refusals == n + 1
    before = len(service.calls)
    paused = await ask(athena, "browser_login", run_ctx(), site="Hosting")
    assert paused.is_error and "paused" in paused.content and len(service.calls) == before
    assert await athena.browser.try_login(athena.site_logins.get(row.id), by="cto") == (True, "Athena signed in to Hosting.")  # an Admin's test frees it
    assert athena.site_logins.get(row.id).refusals == 0 and calls


@pytest.fixture
def sending(tmp_path: Any, monkeypatch: pytest.MonkeyPatch, service: Service) -> Athena:  # noqa: F811
    """An Athena whose people let her send whatever she writes for Klasio."""
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    a = Athena(make_config(tmp_path, features={**ON, "accounts": True, "auto_send": True}, products=["Klasio", "FlyWP"]), client=FakeClient([]))
    a.services.save("browser", by="cto", mode="bundled", values={"api_key": SECRET})
    a.browser.transport = httpx.MockTransport(service)
    with a.db.session() as s:
        s.scalars(select(Product).where(Product.name == "Klasio")).one().settings = {"auto_send": "all"}
    update_profile(a.db, "lead", by="test", auto_send="all", auto_send_permitted=True)
    return a


@pytest.mark.parametrize("how", ["login", "typed", "other case", "no case", "busy", "none"])
async def test_what_a_login_shows_never_goes_out_in_an_automatic_reply(sending: Athena, service: Service, how: str) -> None:  # noqa: F811
    athena = sending
    add(athena, totp="")
    signing(service)
    case_id, other = new_case(athena, "Klasio"), new_case(athena, "Klasio")
    with athena.db.session() as s:
        s.get(Case, case_id).assignee = "lead"
    ctx = run_ctx(None if how == "no case" else other if how == "other case" else case_id, origin="proactive")
    if how == "typed":
        await ask(athena, "browser_navigate", ctx, url="https://app.example.com/login")
        out = await ask(athena, "browser_type", ctx, ref="e3", text="{{secret:Hosting.password}}")
        assert (await approve(athena, out.queued_draft)).status == "sent"
    elif how != "none":
        if how == "busy":
            service.fail["sign_in"] = (429, "every browser page is in use right now", "busy")
        assert (await ask(athena, "browser_login", ctx, site="Hosting")).is_error is (how == "busy")
    looked_at = new_case(athena, "Klasio")
    assert not (await ask(athena, "get_case", ctx, case_id=looked_at)).is_error
    assert athena.db.kv_get("signed_in", looked_at) is None  # reading another case carries nothing there
    out = await ask(athena, "draft_reply", ctx, case_id=case_id, body="Hi, your balance is 100.", confidence=0.95)
    assert not out.is_error, out.content
    with athena.db.session() as s:
        d = s.scalars(select(Draft).where(Draft.case_id == case_id, Draft.kind == "reply")).one()
        d.meta = {**d.meta, "verification": {"status": "verified", "revision": d.revision, "counts": {"supported": 1, "unsupported": 0, "unverifiable": 0}}}
    with athena.db.session() as s:
        said = evaluate(athena.db, s.get(Draft, d.id), s.get(Case, case_id), config=athena.config, identity=athena.dispatcher.identity)
    assert (said.plan is not None, said.reason) == ((True, "") if how in ("busy", "none") else (False, "signed_in"))


async def test_a_sign_in_that_never_started_leaves_the_run_as_it_was(athena: Athena, service: Service) -> None:  # noqa: F811
    add(athena)
    signing(service)
    ctx = run_ctx()
    for status, code in ((429, "busy"), (404, "invalid")):
        service.fail["sign_in"] = (status, "unknown step" if status == 404 else "every page is in use", code)
        assert (await ask(athena, "browser_login", ctx, site="Hosting")).is_error
        assert not (await ask(athena, "browser_navigate", ctx, url="https://other.example.net/")).is_error


async def test_taking_a_code_says_nothing_about_how_the_sign_in_went(athena: Athena) -> None:  # noqa: F811
    row, store = add(athena), athena.site_logins
    store.used(row.id, problem="the site didn't accept the password", refused=True)
    assert await athena.browser._secret_text(row, "code")
    now_is = store.get(row.id)
    assert (now_is.refusals, now_is.last_problem) == (1, "the site didn't accept the password") and now_is.code_step


async def test_an_unclear_answer_neither_counts_nor_clears_the_refusals(athena: Athena, service: Service) -> None:  # noqa: F811
    row = add(athena)
    athena.site_logins.used(row.id, problem="no", refused=True)
    service.do_sign_in = lambda b: service.page(signed_in=False)  # type: ignore[attr-defined]
    out = await ask(athena, "browser_login", run_ctx(), site="Hosting")
    assert not out.is_error and "doesn't show whether it worked" in out.content and athena.site_logins.get(row.id).refusals == 1
    assert audits(athena)[-1].detail["sure"] is False
    ok, words = await athena.browser.try_login(row, by="cto")
    assert ok and "doesn't say whether it worked" in words and athena.site_logins.get(row.id).refusals == 0  # an Admin looked


async def test_runs_at_the_same_time_stop_together_when_a_login_is_refused(athena: Athena, service: Service) -> None:  # noqa: F811
    row, tried = add(athena), []

    def no(b: dict[str, Any]) -> httpx.Response:
        tried.append(b)
        return httpx.Response(422, json={"error": "the site didn't accept the password", "code": "denied"})

    async def slowly(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.02)  # as a real site: the other runs get their turn meanwhile
        return service(request)

    service.do_sign_in = no  # type: ignore[attr-defined]
    athena.browser.transport = httpx.MockTransport(slowly)
    out = await asyncio.gather(*(ask(athena, "browser_login", run_ctx(None, f"run_00000000000{n}"), site="Hosting") for n in range(8)))
    assert len(tried) == MAX_REFUSALS == athena.site_logins.get(row.id).refusals and sum("paused" in o.content for o in out) == 8 - MAX_REFUSALS


async def test_naming_another_case_never_opens_its_products_login(athena: Athena, service: Service) -> None:  # noqa: F811
    klasio, flywp = new_case(athena, "Klasio"), new_case(athena, "FlyWP")
    add(athena, product_id=draft_product(athena, klasio))
    calls = signing(service)
    for ctx in (run_ctx(flywp), run_ctx(flywp, origin="proactive"), run_ctx(None, origin="proactive")):
        out = await ask(athena, "browser_login", ctx, site="Hosting", case_id=klasio)
        assert out.is_error and "no site login" in out.content
    assert not calls
    assert not (await ask(athena, "browser_login", run_ctx(klasio, origin="proactive"), site="Hosting")).is_error


async def test_the_browser_service_keeps_a_signed_in_run_to_its_sites(athena: Athena, service: Service) -> None:  # noqa: F811
    add(athena)
    signing(service)
    ctx = run_ctx()
    await ask(athena, "browser_login", ctx, site="Hosting")
    await ask(athena, "browser_navigate", ctx, url="https://app.example.com/go")
    await ask(athena, "browser_navigate", run_ctx(None, "run_000000000009"), url="https://app.example.com/")
    assert [b.get("only") for step, b in service.calls if step == "navigate"] == [["app.example.com"], None]


async def test_a_test_says_which_other_sites_the_page_wanted(athena: Athena, service: Service) -> None:  # noqa: F811
    row = add(athena)
    service.do_sign_in = lambda b: service.say(url="https://app.example.com/", title="", snapshot="", blocked=[  # type: ignore[attr-defined]
        {"target": "cdn.example.net:443", "reason": "not on the list"}])
    ok, words = await athena.browser.try_login(row, by="cto")
    assert ok and "cdn.example.net" in words and "trust them with the password" in words


async def test_a_refused_place_for_the_password_is_in_the_audit_log(athena: Athena, service: Service) -> None:  # noqa: F811
    add(athena)
    service.fail["sign_in"] = (403, "the page is on evil.example.net, which isn't one of this login's allowed sites, so nothing was typed", "unsafe")
    out = await ask(athena, "browser_login", run_ctx(), site="Hosting")
    log = audits(athena)[-1]
    assert out.is_error and log.action == "browser.sign_in_refused" and "evil.example.net" in log.detail["reason"]


def test_a_password_travels_inside_the_network_or_over_https_only() -> None:
    assert all(map(_keeps_secrets, ("http://browser:8090", "https://browser.example.com", "http://127.0.0.1:8090", "http://10.0.0.4", "http://localhost")))
    assert not any(map(_keeps_secrets, ("http://browser.example.com", "http://93.184.216.34:8090", "http://[2606:4700:4700::1111]")))


async def test_no_password_is_sent_to_a_browser_service_over_plain_http(athena: Athena, service: Service) -> None:  # noqa: F811
    add(athena)
    athena.services.save("browser", by="cto", mode="existing", url="http://browser.example.com", values={"api_key": SECRET}, admin=True)
    out = await ask(athena, "browser_login", run_ctx(), site="Hosting")
    assert out.is_error and "without https" in out.content and not service.calls


def test_sites_match_as_the_browser_service_matches_them() -> None:
    from athena_browser.netguard import Policy, allowed_site

    for host in ("example.com", "a.example.com", "badexample.com", "example.com.evil.net", "a.b.example.com"):
        for rule in ("example.com", "*.example.com"):
            assert site_allowed(host, [rule]) == allowed_site(host, Policy(domains=((rule,),))), (host, rule)


# ----- a secret named in browser_type ------------------------------------------------------------------------------------------


def test_a_named_secret_stands_alone() -> None:
    assert reference("{{secret:Hosting.password}}") == ("Hosting", "password") and reference(" {{ secret: a.b.code }} ") == ("a.b", "code")
    assert reference("hello {{name}}") is None and reference("the secret: x") is None
    for text in ("x {{secret:Hosting.password}}", "{{secret:Hosting}}", "{{secret:Hosting.totp}}", "{{secret:Hosting.password}}{{secret:Hosting.code}}"):
        with pytest.raises(ValueError):
            reference(text)


async def test_a_named_secret_is_filled_in_only_once_it_is_approved(athena: Athena, service: Service) -> None:  # noqa: F811
    add(athena)
    case_id, ctx = new_case(athena), run_ctx()
    ctx.case_id = case_id
    await ask(athena, "browser_navigate", ctx, url="https://app.example.com/login")
    out = await ask(athena, "browser_type", ctx, ref="e3", text="{{secret:Hosting.password}}", submit=True)
    assert out.queued_draft, out.content
    with athena.db.session() as s:
        d = s.get(Draft, out.queued_draft)
    assert "the stored password of the site login “Hosting”" in d.body and "{{secret:Hosting.password}}" in json.dumps(d.action)
    prepared = next(b for step, b in service.calls if step == "prepare_secret")
    assert prepared["secret"] == {"kind": "password", "domains": ["app.example.com"]}
    free_of(d.body + json.dumps(d.action) + json.dumps(service.calls), PASSWORD)
    done = await approve(athena, d.id)
    act = next(b for step, b in service.calls if step == "act_secret")
    assert done.status == "sent" and act["text"] == PASSWORD and act["secret"] == prepared["secret"]
    free_of(json.dumps([a.detail for a in audits(athena)]), PASSWORD)


async def test_an_approved_run_never_types_a_persons_own_password(athena: Athena, service: Service) -> None:  # noqa: F811
    add(athena, owner_user_id="cto")
    ctx = run_ctx(new_case(athena), origin="web", operator="cto")
    await ask(athena, "browser_navigate", ctx, url="https://app.example.com/login")
    out = await ask(athena, "browser_type", ctx, ref="e3", text="{{secret:Hosting.password}}")
    with pytest.raises(DispatchError, match="no site login"):
        await approve(athena, out.queued_draft)
    assert "act_secret" not in service.names() and not service.waiting  # and the page isn't kept for nothing


@pytest.mark.parametrize("step", ["prepare_secret", "act_secret"])
async def test_an_older_browser_service_is_never_given_a_secret_to_type(athena: Athena, service: Service, step: str) -> None:  # noqa: F811
    add(athena)
    ctx = run_ctx(new_case(athena))
    await ask(athena, "browser_navigate", ctx, url="https://app.example.com/login")
    service.fail[step] = (404, "unknown step", "invalid")
    out = await ask(athena, "browser_type", ctx, ref="e3", text="{{secret:Hosting.password}}")
    if step == "prepare_secret":
        assert out.is_error and "older than Athena" in out.content and not out.queued_draft
    else:
        with pytest.raises(DispatchError, match="older than Athena"):
            await approve(athena, out.queued_draft)
    assert not {"prepare", "act"} & set(service.names()) and not service.waiting


# ----- the settings page and the API -------------------------------------------------------------------------------------------

ADMIN, LEAD = ("cto", "cto-token"), ("lead", "lead-token")


def test_an_admin_adds_changes_tests_and_deletes_a_login(athena: Athena, service: Service) -> None:  # noqa: F811
    signing(service)
    http, url = TestClient(create_app(athena)), "/settings/site-logins"
    assert "No logins yet" in http.get(url, auth=ADMIN).text
    form = {"token": token(http.get(f"{url}/new", auth=ADMIN).text), **BASE, "allowed_domains": "", "use": "all", "owner_user_id": "lead"}
    wrong = http.post(url, data={**form, "login_url": "http://app.example.com"}, auth=ADMIN)
    assert wrong.status_code == 400 and "needs https" in wrong.text and 'value="Hosting"' in wrong.text
    made = http.post(url, data=form, auth=ADMIN, follow_redirects=False)
    one = made.headers["location"].split("?")[0]
    row = athena.site_logins.all()[0]
    assert made.status_code == 303 and one.endswith(row.id) and row.owner_user_id is None  # "All of Athena's work" was picked
    pages = [http.get(made.headers["location"], auth=ADMIN).text, http.get(url, auth=ADMIN).text, wrong.text]
    pages.append(http.post(f"{one}/test", data={"token": form["token"]}, auth=ADMIN).text)
    assert "Athena signed in to Hosting." in pages[-1] and "Works" in http.get(url, auth=ADMIN).text
    for page in pages:
        free_of(page, PASSWORD, SEED)
    http.post(one, data={**form, "password": "", "totp": "", "name": "Hosting two", "use": "person"}, auth=ADMIN)
    row = athena.site_logins.get(row.id)
    assert (row.name, row.owner_user_id, athena.site_logins.secrets(row)["password"]) == ("Hosting two", "lead", PASSWORD)
    assert http.post(f"{one}/delete", data={"token": form["token"]}, auth=ADMIN).status_code == 400 and athena.site_logins.all()
    assert http.post(f"{one}/delete", data={"token": form["token"], "sure": "on"}, auth=ADMIN, follow_redirects=False).status_code == 303
    assert not athena.site_logins.all() and http.get(one, auth=ADMIN).status_code == 404


def test_a_lead_never_sees_or_changes_a_site_login(athena: Athena) -> None:  # noqa: F811
    athena.config.reviewer("lead").role = "lead"
    row, http = add(athena), TestClient(create_app(athena))
    api, page = f"/api/site-logins/{row.id}", f"/settings/site-logins/{row.id}"
    for method, path in (("GET", "/settings/site-logins"), ("GET", "/settings/site-logins/new"), ("GET", page), ("GET", "/api/site-logins"),
                         ("POST", "/settings/site-logins"), ("POST", page), ("POST", f"{page}/test"), ("POST", f"{page}/delete"),
                         ("POST", "/api/site-logins"), ("PATCH", api), ("DELETE", api), ("POST", f"{api}/test")):
        more = {} if method in ("GET", "DELETE") else {"json": {}} if path.startswith("/api") else {"data": {}}
        assert http.request(method, path, auth=LEAD, **more).status_code == 403, (method, path)
    assert "/settings/site-logins" not in http.get("/settings", auth=LEAD).text and "/settings/site-logins" in http.get("/settings", auth=ADMIN).text


def test_the_api_takes_secrets_and_never_gives_them_back(athena: Athena, service: Service) -> None:  # noqa: F811
    signing(service)
    http = TestClient(create_app(athena))
    made = http.post("/api/site-logins", json=BASE, auth=ADMIN)
    path = f"/api/site-logins/{made.json()['id']}"
    answers = [made, http.get("/api/site-logins", auth=ADMIN), http.patch(path, json={"username": "ann"}, auth=ADMIN), http.post(f"{path}/test", auth=ADMIN)]
    assert [r.status_code for r in answers] == [201, 200, 200, 200] and answers[3].json() == {"ok": True, "detail": "Athena signed in to Hosting."}
    refused = http.post("/api/site-logins", json={**BASE, "name": "Two", "login_url": f"http://x.example.com/?p={quote(PASSWORD)}"}, auth=ADMIN)
    assert refused.status_code == 422
    free_of("".join(r.text for r in [*answers, refused]), PASSWORD, SEED)
    assert http.delete(path, auth=ADMIN).json() == {"deleted": made.json()["id"]} and http.patch(path, json={}, auth=ADMIN).status_code == 404


def test_there_are_no_site_logins_until_the_browsers_features_are_on(world: Any) -> None:  # noqa: F811
    a, *_ = world
    assert a.site_logins is None and "browser_login" not in a.toolbox.tools
    with client_for(a, "ada") as http:
        assert http.get("/settings/site-logins").status_code == 404 and "site-logins" not in http.get("/settings").text


# ----- with the real service ---------------------------------------------------------------------------------------------------


async def test_athena_signs_in_to_a_real_site_and_no_secret_is_left_anywhere(athena: Athena, site: Any, executable: str | None,  # noqa: F811
                                                                              caplog: pytest.LogCaptureFixture) -> None:
    from athena_browser.app import create_app as browser_app
    from athena_browser.sessions import Sessions

    from test_browser_signin import PASSWORD as REAL
    from test_browser_signin import USER

    bank = Bank(site, home=HOME + f"<p id=x></p><script>x.textContent = {json.dumps('Your password: ' + REAL)}; console.log(x.textContent)</script>")
    site.html("/second", CODE)
    athena.config.diagnostics_allow_private_targets = True  # the fixture site has no https
    row = add(athena, login_url=site.url("app.example.test"), username=USER, password=REAL)
    sessions = Sessions(executable=executable, sandbox=os.environ.get("BROWSER_SANDBOX", "1") != "0")
    athena.browser.transport = httpx.ASGITransport(app=browser_app(SECRET, sessions))
    ctx, said = run_ctx(new_case(athena)), []
    try:
        with caplog.at_level(logging.DEBUG):
            said.append(await ask(athena, "browser_login", ctx, site="Hosting"))
            said += [await ask(athena, name, ctx) for name in ("browser_snapshot", "browser_console", "browser_network", "browser_screenshot")]
            said.append(await ask(athena, "browser_navigate", ctx, url=site.url("evil.example.test")))
            await athena.browser.finish(ctx.run_id)
        assert "Dashboard" in said[0].content, said[0].content
        assert [o.is_error for o in said] == [False] * 4 + [True, True] and not sessions.runs
        assert len(bank.posts) == 2 and athena.site_logins.get(row.id).code_step in (totp.counter(), totp.counter() - 1)
        with athena.db.session() as s:
            stored = [r.task for r in s.scalars(select(AgentRun))]
        free_of("".join(o.content for o in said) + caplog.text + json.dumps([a.detail for a in audits(athena)]) + "".join(stored),
                REAL, SEED, bank.posts[1]["otp"])
    finally:
        await sessions.stop()
