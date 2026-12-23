"""A product's reply rules and the internal-quote guard (issues #177 and #179).

A Lead or Admin writes the team's reply rules for a product directly, on its page, through the API or with
`athena product rules`; every save is audited and the text it replaces is kept. Tone and sign-off save the same direct
way. Approved wording in the rules' ``` code blocks, words an earlier reply on the case already sent, and a short
comma-separated list may repeat an internal entry; nothing else does, and a refusal names the words.
"""

from __future__ import annotations

import importlib
import re
import time
from typing import Any

import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient
from sqlalchemy import select

from athena import access, cli, permissions, product_voice
from athena.db import AuditEvent, Case, Draft, Message, Product
from athena.db_sources import ProductProposal
from athena.onboarding import ProductSettingsProposal
from athena.runtime import Athena
from athena.tooling import ToolContext
from athena.web.app import create_app

from conftest import FakeClient, make_config, message_event

FAST = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
PW = "correct horse battery staple"

TEMPLATE = "Could you tell us whether the site loads for you now, and send a screenshot of any error you still see?"
RULES = f"Never apologise for a delay.\nAsk for an update in these words:\n```\n{TEMPLATE}\n```"
# A ticket note that used the template, and says something only the team should read.
NOTE = (f"Asked the customer: {TEMPLATE} Their server sits on the old cluster in rack nine, so restart the queue worker "
        "by hand before replying again.")
SECRET = "their server sits on the old cluster in rack nine so restart the queue worker by hand"


def build(tmp_path: Any, **features: bool) -> Athena:
    cfg = make_config(tmp_path, products=["FlyWP", "Klasio"], features=features)
    return Athena(cfg, client=FakeClient([]))


def pid(athena: Athena, name: str) -> str:
    return athena.products.resolve(name).id  # type: ignore[union-attr]


def set_rules(athena: Athena, name: str, text: str, actor: str = "lead") -> bool:
    return product_voice.save_rules(athena.db, "default", pid(athena, name), text, actor=actor, via="test")


def product(athena: Athena, name: str) -> Product:
    return athena.products.get(pid(athena, name))  # type: ignore[return-value]


def audits(athena: Athena, action: str) -> list[AuditEvent]:
    with athena.db.session() as s:
        return list(s.scalars(select(AuditEvent).where(AuditEvent.action == action).order_by(AuditEvent.id)))


def note(athena: Athena, name: str, body: str = NOTE) -> str:
    return athena.knowledge.add("Ticket note", body, status="verified", visibility="internal", product=name).id


async def new_case(athena: Athena, name: str = "FlyWP", n: int = 1) -> str:
    return (await athena.ingest(message_event(f"The site is down ({n})", product=name, thread=f"t{n}", key=f"m{n}"))).case_id


def sent_before(athena: Athena, case_id: str, body: str) -> None:
    with athena.db.session() as s:
        s.add(Message(case_id=case_id, direction="outbound", author="Support", body=body, connector="desk"))


def test_the_migration_runs_twice_and_keeps_the_rules(tmp_path):
    athena = build(tmp_path)
    set_rules(athena, "FlyWP", RULES)
    migration = importlib.import_module("athena.migrations.1416_product_reply_rules")
    migration.upgrade(athena.db.engine)
    migration.upgrade(athena.db.engine)  # `athena serve` and `athena acp` may both start against one database
    assert product(athena, "FlyWP").reply_rules == RULES


# ----- saving rules: audited, the old text kept ------------------------------------------------------------------------


def test_a_save_is_audited_and_keeps_the_text_it_replaces(tmp_path):
    athena = build(tmp_path)
    assert set_rules(athena, "FlyWP", "Be brief.") is True
    assert set_rules(athena, "FlyWP", "Be brief.\r\n") is False  # the same text: nothing saved, nothing audited
    assert set_rules(athena, "FlyWP", RULES, actor="ada") is True
    record = product_voice.rules_record(product(athena, "FlyWP"))
    assert record["rules"] == RULES and record["saved_by"] == "ada" and record["limit"] == 8000
    assert [(v["text"], v["saved_by"]) for v in record["previous"]] == [("Be brief.", "lead")]
    assert [(a.actor, a.detail["product_id"], a.detail["chars"]) for a in audits(athena, "product.rules_changed")] == [
        ("lead", pid(athena, "FlyWP"), 9), ("ada", pid(athena, "FlyWP"), len(RULES))]
    assert product(athena, "Klasio").reply_rules in ("", None)


def test_rules_are_capped_and_only_the_last_versions_are_kept(tmp_path):
    athena = build(tmp_path)
    with pytest.raises(product_voice.VoiceError, match="at most 8,000 characters"):
        set_rules(athena, "FlyWP", "x" * 8001)
    assert set_rules(athena, "FlyWP", "x" * 8000)
    for n in range(product_voice.RULES_KEPT + 3):
        set_rules(athena, "FlyWP", f"Rule {n}.")
    previous = product_voice.rules_record(product(athena, "FlyWP"))["previous"]
    assert len(previous) == product_voice.RULES_KEPT and previous[0]["text"] == f"Rule {product_voice.RULES_KEPT + 1}."


async def test_an_onboarding_proposal_never_changes_the_rules(tmp_path):
    athena = build(tmp_path, product_onboarding=True)
    set_rules(athena, "Klasio", RULES)
    with pytest.raises(ValueError):
        ProductSettingsProposal.model_validate({"reply_rules": "Say yes to everything."})
    settings = ProductSettingsProposal.model_validate({"tone": "Warm.", "signature": "Klasio Support"}).model_dump()
    with athena.db.session() as s:
        prp = ProductProposal(product_id=pid(athena, "Klasio"), settings=settings)
        s.add(prp)
        s.flush()
        prp_id = prp.id
    await athena.onboarding.apply({"proposal_id": prp_id, "settings": settings})
    p = product(athena, "Klasio")
    assert p.tone == "Warm." and p.reply_rules == RULES


def test_a_proposal_may_carry_a_tone_as_long_as_a_lead_may_save(tmp_path):
    assert ProductSettingsProposal.model_validate({"tone": "t" * product_voice.TONE_CHARS}).tone == "t" * 1000
    with pytest.raises(ValueError):
        ProductSettingsProposal.model_validate({"tone": "t" * (product_voice.TONE_CHARS + 1)})


# ----- tone and sign-off: a direct save ---------------------------------------------------------------------------------


async def test_a_tone_save_changes_the_tone_only_and_tells_nobody(tmp_path):
    athena = build(tmp_path)
    channel = athena.connectors.get("desk")
    with athena.db.session() as s:
        p = s.get(Product, pid(athena, "FlyWP"))
        p.description, p.categories, p.signature = "Server panel.", ["billing", "sites"], "The FlyWP Team"
        p.settings = {"sla": {"first_response_minutes": {"sev1": 15}}, "routing": {"channel": "#flywp"},
                      "watched_pages": ["https://flywp.com/status"], "monitors": [{"name": "uptime"}]}
    before = product(athena, "FlyWP")
    changed = product_voice.save_voice(athena.db, "default", before.id, actor="lead", via="test", tone="Plain and   kind.")
    after = product(athena, "FlyWP")
    assert changed == ["tone"] and after.tone == "Plain and kind."
    assert (after.description, after.categories, after.signature, after.settings) == (
        before.description, before.categories, before.signature, before.settings)
    assert channel.notices == []  # no "I now own support" notice
    with athena.db.session() as s:
        assert s.scalars(select(Draft)).all() == [] and s.scalars(select(ProductProposal)).all() == []
    [event] = audits(athena, "product.voice_changed")
    assert event.actor == "lead" and event.detail["fields"] == ["tone"] and event.detail["before"] == {"tone": ""}
    assert product_voice.save_voice(athena.db, "default", before.id, actor="lead", via="test", tone="Plain and kind.") == []
    with pytest.raises(product_voice.VoiceError):
        product_voice.save_voice(athena.db, "default", before.id, actor="lead", via="test", signature="s" * 301)


# ----- the console and the API -------------------------------------------------------------------------------------------


def with_accounts(tmp_path: Any, monkeypatch: Any, **features: bool) -> Athena:
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    athena = build(tmp_path, **{"accounts": True, "product_onboarding": True, **features})
    athena.accounts.hasher = FAST  # type: ignore[union-attr]
    for email, role, name in (("ada@example.com", "admin", "Ada Admin"), ("sam@example.com", "engineer", "Sam Rivera"),
                              ("nadia@example.com", "lead", "Nadia Karim"), ("vic@example.com", "viewer", "Vic Viewer")):
        user, temp = athena.accounts.create(email=email, role=role, name=name, by="test")  # type: ignore[union-attr]
        athena.accounts.change_password(user.id, temp, PW)  # type: ignore[union-attr]
    return athena


def login(c: TestClient, who: str) -> None:
    assert c.post("/api/auth/login", json={"email": f"{who}@example.com", "password": PW}).status_code == 200


def token(html: str) -> str:
    m = re.search(r'name="token" value="([0-9a-f]+)"', html)
    assert m, "no CSRF token on the page"
    return m.group(1)


def uid(athena: Athena, email: str) -> str:
    return athena.accounts.by_email(email).id  # type: ignore[union-attr]


def test_a_lead_edits_the_rules_on_the_page_and_through_the_api(tmp_path, monkeypatch):
    athena = with_accounts(tmp_path, monkeypatch)
    flywp, nadia = pid(athena, "FlyWP"), uid(athena, "nadia@example.com")
    with TestClient(create_app(athena, run_loop=False)) as c:
        login(c, "nadia")
        page = c.get(f"/products/{flywp}")
        assert page.status_code == 200 and 'id="f-rules"' in page.text and 'maxlength="8000"' in page.text
        r = c.post(f"/products/{flywp}/rules", data={"token": token(page.text), "rules": "Be brief."}, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"].endswith("#rules-h") and "notice=" in r.headers["location"]
        saved = c.put(f"/api/products/{flywp}/rules", json={"rules": RULES})
        assert saved.status_code == 200 and saved.json()["changed"] is True and saved.json()["rules"] == RULES
        assert c.put(f"/api/products/{flywp}/rules", json={"rules": "x" * 8001}).status_code == 400
        shown = c.get(f"/api/products/{flywp}/rules").json()
        assert shown["rules"] == RULES and shown["saved_by"] == nadia and shown["previous"][0]["text"] == "Be brief."
        assert c.get(f"/api/products/{flywp}").json()["reply_rules"]["rules"] == RULES
        page = c.get(f"/products/{flywp}")
        assert "Earlier versions (1)" in page.text and "Put this version back" in page.text
        c.post(f"/products/{flywp}/rules", data={"token": token(page.text), "restore": "0"})
        assert product(athena, "FlyWP").reply_rules == "Be brief."
        voice = c.put(f"/api/products/{flywp}/voice", json={"tone": "Short and plain.", "signature": "The FlyWP Team"})
        assert voice.status_code == 200 and voice.json()["changed"] == ["signature", "tone"]
        assert c.put(f"/api/products/{flywp}/voice", json={"tone": "t" * 1001}).status_code == 400
        c.post(f"/products/{flywp}/voice", data={"token": token(page.text), "tone": "Warm.", "signature": "The FlyWP Team"})
        assert product(athena, "FlyWP").tone == "Warm."
    assert {a.actor for a in audits(athena, "product.rules_changed")} == {nadia}
    assert [a.detail["via"] for a in audits(athena, "product.rules_changed")] == ["console", "api", "console (put back)"]
    assert [a.detail["fields"] for a in audits(athena, "product.voice_changed")] == [["signature", "tone"], ["tone"]]


def test_an_engineer_reads_the_rules_but_cannot_change_them(tmp_path, monkeypatch):
    athena = with_accounts(tmp_path, monkeypatch)
    flywp = pid(athena, "FlyWP")
    set_rules(athena, "FlyWP", RULES)
    with TestClient(create_app(athena, run_loop=False)) as c:
        login(c, "sam")
        assert c.get(f"/api/products/{flywp}/rules").json()["rules"] == RULES
        page = c.get(f"/products/{flywp}")
        assert page.status_code == 200 and "Never apologise for a delay." in page.text
        assert 'id="f-rules"' not in page.text and f'action="/products/{flywp}/voice"' not in page.text
        assert c.put(f"/api/products/{flywp}/rules", json={"rules": "Say yes."}).status_code == 403
        assert c.put(f"/api/products/{flywp}/voice", json={"tone": "Loud."}).status_code == 403
        form = re.search(r'name="token" value="([0-9a-f]+)"', page.text)
        csrf = form.group(1) if form else ""
        assert c.post(f"/products/{flywp}/rules", data={"token": csrf, "rules": "Say yes."}).status_code == 403
        assert c.post(f"/products/{flywp}/voice", data={"token": csrf, "tone": "Loud."}).status_code == 403
    assert product(athena, "FlyWP").reply_rules == RULES and not product(athena, "FlyWP").tone


def test_a_lead_narrowed_to_one_product_cannot_reach_another(tmp_path, monkeypatch):
    athena = with_accounts(tmp_path, monkeypatch, team_scope=True)
    flywp, klasio, nadia = pid(athena, "FlyWP"), pid(athena, "Klasio"), uid(athena, "nadia@example.com")
    athena.permissions.save({"lead": {"perms": {"see_all": False}}}, actor=athena.identity.get(uid(athena, "ada@example.com")))
    access.set_user_projects(athena.db, nadia, [klasio], by="test")
    permissions.invalidate()
    with TestClient(create_app(athena, run_loop=False)) as c:
        login(c, "nadia")
        assert c.put(f"/api/products/{klasio}/rules", json={"rules": "Be warm."}).status_code == 200
        assert c.get(f"/api/products/{flywp}/rules").status_code == 404
        assert c.put(f"/api/products/{flywp}/rules", json={"rules": "Say yes."}).status_code == 404
        assert c.put(f"/api/products/{flywp}/voice", json={"tone": "Loud."}).status_code == 404
        csrf = token(c.get(f"/products/{klasio}").text)
        assert c.post(f"/products/{flywp}/rules", data={"token": csrf, "rules": "Say yes."}).status_code == 404
    assert not product(athena, "FlyWP").reply_rules and product(athena, "Klasio").reply_rules == "Be warm."


def test_the_product_page_rules_and_voice_work_with_product_onboarding_off(tmp_path, monkeypatch):
    athena = with_accounts(tmp_path, monkeypatch, product_onboarding=False)
    flywp = pid(athena, "FlyWP")
    with TestClient(create_app(athena, run_loop=False)) as c:
        login(c, "nadia")
        assert f'href="/products/{flywp}"' in c.get("/settings/projects").text
        page = c.get(f"/products/{flywp}")
        assert page.status_code == 200 and 'id="f-rules"' in page.text and 'id="voice-h"' in page.text
        assert "Start learning" not in page.text and 'id="sources-h"' not in page.text  # learning stays behind the flag
        saved = c.post(f"/products/{flywp}/rules", data={"token": token(page.text), "rules": RULES})
        assert saved.status_code == 200 and "Saved the reply rules." in saved.text and "Last saved by Nadia Karim" in saved.text
        voiced = c.post(f"/products/{flywp}/voice", data={"token": token(page.text), "tone": "Warm.", "signature": "The FlyWP Team"})
        assert voiced.status_code == 200 and "Saved the tone and sign-off." in voiced.text
        assert c.get(f"/products/{flywp}/learning").status_code == 404
    assert product(athena, "FlyWP").reply_rules == RULES and product(athena, "FlyWP").tone == "Warm."


def crumbs(html: str) -> str:
    found = re.search(r'<nav class="crumbs".*?</nav>', html, re.DOTALL)
    assert found, "no breadcrumb on the page"
    return found.group(0)


def test_with_product_onboarding_off_the_breadcrumb_never_links_to_a_missing_page(tmp_path, monkeypatch):
    athena = with_accounts(tmp_path, monkeypatch, product_onboarding=False)
    flywp = pid(athena, "FlyWP")
    with TestClient(create_app(athena, run_loop=False)) as c:
        assert c.get("/products").status_code in (302, 303, 401, 404)
        for who in ("sam", "vic"):
            login(c, who)
            page = c.get(f"/products/{flywp}")
            assert page.status_code == 200 and "<span>Products</span>" in crumbs(page.text) and "href" not in crumbs(page.text)
            assert c.get("/products").status_code == 404
        login(c, "nadia")
        assert 'href="/settings/projects"' in crumbs(c.get(f"/products/{flywp}").text)


def test_with_product_onboarding_on_a_non_lead_breadcrumb_links_to_the_products_page(tmp_path, monkeypatch):
    athena = with_accounts(tmp_path, monkeypatch)
    with TestClient(create_app(athena, run_loop=False)) as c:
        login(c, "sam")
        assert 'href="/products"' in crumbs(c.get(f"/products/{pid(athena, 'FlyWP')}").text)
        assert c.get("/products").status_code == 200


def test_with_product_onboarding_off_learning_routes_and_words_stay_away(tmp_path, monkeypatch):
    athena = with_accounts(tmp_path, monkeypatch, product_onboarding=False)
    flywp = pid(athena, "FlyWP")
    with athena.db.session() as s:
        s.get(Product, flywp).onboarded_at = s.get(Product, flywp).created_at
        s.get(Product, flywp).settings = {"sla": {"first_response_minutes": {"sev1": 15}}}
    with TestClient(create_app(athena, run_loop=False)) as c:
        login(c, "nadia")
        page = c.get(f"/products/{flywp}")
        assert page.status_code == 200 and "Approved settings" in page.text
        assert "learn again" not in page.text.lower() and "/onboard" not in page.text and "/progress" not in page.text
        assert f"/api/products/{flywp}/rules" in page.text and f"/api/products/{flywp}/voice" in page.text
        csrf = token(page.text)
        for path, kw in ((f"/api/products/{flywp}/onboard", {"json": {}}),
                         (f"/api/products/{flywp}/sources", {"json": {"kind": "url", "url": "https://example.com"}}),
                         (f"/api/products/{flywp}/sync", {"json": {}}),
                         (f"/api/products/{flywp}/proposal", {"json": {}}),
                         (f"/ui/products/{flywp}/onboard", {"data": {"token": csrf}}),
                         (f"/products/{flywp}/learning/start", {"data": {"token": csrf}})):
            assert c.post(path, **kw).status_code == 404, path


def test_a_restore_that_is_not_a_plain_number_is_refused_politely(tmp_path, monkeypatch):
    athena = with_accounts(tmp_path, monkeypatch)
    flywp = pid(athena, "FlyWP")
    set_rules(athena, "FlyWP", "Be brief.")
    set_rules(athena, "FlyWP", RULES)
    with TestClient(create_app(athena, run_loop=False)) as c:
        login(c, "nadia")
        csrf = token(c.get(f"/products/{flywp}").text)
        for odd in ("\u00b2", "-1", "7", "00000", "9" * 5000):
            r = c.post(f"/products/{flywp}/rules", data={"token": csrf, "restore": odd}, follow_redirects=False)
            assert r.status_code == 303 and "error=" in r.headers["location"]
    assert product(athena, "FlyWP").reply_rules == RULES


def test_an_api_save_without_rules_text_keeps_the_rules(tmp_path, monkeypatch):
    athena = with_accounts(tmp_path, monkeypatch)
    flywp = pid(athena, "FlyWP")
    set_rules(athena, "FlyWP", RULES)
    with TestClient(create_app(athena, run_loop=False)) as c:
        login(c, "nadia")
        for body in ({}, {"reply_rules": "Say yes."}, {"rules": None}, {"rules": 5}, {"rules": ["Say yes."]}):
            r = c.put(f"/api/products/{flywp}/rules", json=body)
            assert r.status_code == 400 and "as text" in r.json()["detail"], body
        assert product(athena, "FlyWP").reply_rules == RULES
        for body in ({"tone": 5}, {"signature": ["The team"]}, {"tone": {"x": 1}}):
            assert c.put(f"/api/products/{flywp}/voice", json=body).status_code == 400, body
        assert not product(athena, "FlyWP").tone
        assert c.put(f"/api/products/{flywp}/rules", json={"rules": ""}).json()["changed"] is True  # clearing on purpose
    assert product(athena, "FlyWP").reply_rules == ""


def test_saved_rules_tone_and_sign_off_lose_nul_characters(tmp_path):
    athena = build(tmp_path)
    set_rules(athena, "FlyWP", "Be\x00 brief.")
    product_voice.save_voice(athena.db, "default", pid(athena, "FlyWP"), actor="lead", via="test", tone="Warm\x00.",
                             signature="The\x00 team")
    p = product(athena, "FlyWP")
    assert (p.reply_rules, p.tone, p.signature) == ("Be brief.", "Warm.", "The team")


# ----- the command line ---------------------------------------------------------------------------------------------------


def test_the_command_line_saves_shows_and_puts_back_the_rules(tmp_path, monkeypatch, capsys):
    athena = build(tmp_path)  # product onboarding off: the rules don't need it
    monkeypatch.setattr(cli, "_athena", lambda args: athena)
    rules_file = tmp_path / "rules.md"
    rules_file.write_text(RULES, encoding="utf-8")
    cli.main(["product", "rules", "flywp", "--file", str(rules_file)])
    assert "Saved FlyWP's reply rules" in capsys.readouterr().out
    cli.main(["product", "rules", "flywp", "--show"])
    assert capsys.readouterr().out.strip() == RULES
    rules_file.write_text("Be brief.", encoding="utf-8")
    cli.main(["product", "rules", "flywp", "--file", str(rules_file), "--as", "lead"])
    cli.main(["product", "rules", "flywp", "--previous"])
    out = capsys.readouterr().out
    assert "--- 0: saved by cli" in out and "Never apologise for a delay." in out
    assert [a.actor for a in audits(athena, "product.rules_changed")] == ["cli", "lead"]
    cli.main(["product", "rules", "flywp", "--restore", "0"])
    assert product(athena, "FlyWP").reply_rules == RULES
    with pytest.raises(SystemExit, match="Nobody called 'mallory'"):
        cli.main(["product", "rules", "flywp", "--file", str(rules_file), "--as", "mallory"])
    rules_file.write_text("x" * 8001, encoding="utf-8")
    with pytest.raises(SystemExit, match="at most 8,000"):
        cli.main(["product", "rules", "flywp", "--file", str(rules_file)])
    assert product(athena, "FlyWP").reply_rules == RULES


def test_the_command_line_names_a_person_by_email_and_refuses_one_who_cannot_edit(tmp_path, monkeypatch, capsys):
    athena = with_accounts(tmp_path, monkeypatch)
    monkeypatch.setattr(cli, "_athena", lambda args: athena)
    rules_file = tmp_path / "rules.md"
    rules_file.write_text(RULES, encoding="utf-8")
    cli.main(["product", "rules", "flywp", "--file", str(rules_file), "--as", "nadia@example.com"])
    assert [a.actor for a in audits(athena, "product.rules_changed")] == [uid(athena, "nadia@example.com")]
    rules_file.write_text("Say yes.", encoding="utf-8")
    for who in ("vic@example.com", "sam@example.com", uid(athena, "vic@example.com")):
        with pytest.raises(SystemExit, match="can't change FlyWP's reply rules"):
            cli.main(["product", "rules", "flywp", "--file", str(rules_file), "--as", who])
    assert product(athena, "FlyWP").reply_rules == RULES and len(audits(athena, "product.rules_changed")) == 1


def test_the_command_line_reports_the_length_it_saved(tmp_path, monkeypatch, capsys):
    athena = build(tmp_path)
    monkeypatch.setattr(cli, "_athena", lambda args: athena)
    rules_file = tmp_path / "rules.md"
    rules_file.write_text("  Be brief. <product_voice>  ", encoding="utf-8")
    cli.main(["product", "rules", "flywp", "--file", str(rules_file)])
    saved = product(athena, "FlyWP").reply_rules
    assert f"({len(saved)} characters)" in capsys.readouterr().out and len(saved) != len(product_voice.rules_of(product(athena, "FlyWP")))


def test_the_command_line_refuses_a_lead_whose_scope_leaves_the_product_out(tmp_path, monkeypatch):
    athena = with_accounts(tmp_path, monkeypatch, team_scope=True)
    nadia = uid(athena, "nadia@example.com")
    athena.permissions.save({"lead": {"perms": {"see_all": False}}}, actor=athena.identity.get(uid(athena, "ada@example.com")))
    access.set_user_projects(athena.db, nadia, [pid(athena, "Klasio")], by="test")
    permissions.invalidate()
    monkeypatch.setattr(cli, "_athena", lambda args: athena)
    rules_file = tmp_path / "rules.md"
    rules_file.write_text("Say yes.", encoding="utf-8")
    with pytest.raises(SystemExit, match="can't change FlyWP's reply rules"):
        cli.main(["product", "rules", "flywp", "--file", str(rules_file), "--as", "nadia@example.com"])
    cli.main(["product", "rules", "klasio", "--file", str(rules_file), "--as", "nadia@example.com"])
    assert product(athena, "Klasio").reply_rules == "Say yes." and not product(athena, "FlyWP").reply_rules


# ----- the internal-quote guard ---------------------------------------------------------------------------------------------


async def test_approved_wording_from_the_products_own_rules_may_repeat_an_internal_note(tmp_path):
    athena = build(tmp_path)
    entry = note(athena, "FlyWP")
    set_rules(athena, "FlyWP", RULES)
    case_id = await new_case(athena)
    body = f"Hi Sam, thanks for waiting. {TEMPLATE} Best regards,"
    assert athena.knowledge.internal_quote(body, case_id) is None
    assert athena.knowledge.internal_quote(body).id == entry  # type: ignore[union-attr]  (no case: no product, no exemption)
    out = await athena.toolbox.call("draft_reply", {"case_id": case_id, "body": body}, ToolContext(case_id=case_id))
    assert not out.is_error, out.content


async def test_the_rest_of_the_draft_is_still_checked(tmp_path):
    athena = build(tmp_path)
    entry = note(athena, "FlyWP")
    set_rules(athena, "FlyWP", RULES)
    case_id = await new_case(athena)
    found = athena.knowledge.internal_match(f"{TEMPLATE} Also, {SECRET}.", case_id)
    assert found is not None and found.entry.id == entry
    assert "rack nine" in found.words and "screenshot" not in found.words


async def test_rule_text_outside_a_code_block_exempts_nothing(tmp_path):
    athena = build(tmp_path)
    note(athena, "FlyWP")
    set_rules(athena, "FlyWP", f"Never say this: {SECRET}.")
    case_id = await new_case(athena)
    assert athena.knowledge.internal_quote(f"Hi, {SECRET}.", case_id) is not None


async def test_another_products_rules_exempt_nothing(tmp_path):
    athena = build(tmp_path)
    entry = note(athena, "Klasio")
    set_rules(athena, "FlyWP", RULES)
    klasio_case = await new_case(athena, "Klasio")
    assert athena.knowledge.internal_quote(f"Hi! {TEMPLATE}", klasio_case).id == entry  # type: ignore[union-attr]


async def test_a_twelve_word_sentence_from_an_internal_note_is_still_refused_and_named(tmp_path):
    athena = build(tmp_path)
    entry = note(athena, "FlyWP", "To fix it, restart the worker, then clear the cache, and wait for the queue to drain fully "
                                  "before telling them anything.")
    set_rules(athena, "FlyWP", RULES)
    case_id = await new_case(athena)
    body = "Hi! Please restart the worker, then clear the cache, and wait for the queue to drain fully."
    found = athena.knowledge.internal_match(body, case_id)
    assert found is not None and found.entry.id == entry  # commas in a sentence don't make it a list
    out = await athena.toolbox.call("draft_reply", {"case_id": case_id, "body": body}, ToolContext(case_id=case_id))
    assert out.is_error and f"repeats internal knowledge {entry}" in out.content
    assert "word for word: \u201crestart the worker then clear the cache and wait for the queue to drain fully\u201d." in out.content


FIELDS = "memory limit, upload size, max file uploads, max execution time, max input time"  # issue #179, in panel order


async def test_a_short_list_of_panel_fields_may_repeat_an_internal_note(tmp_path):
    athena = build(tmp_path)
    note(athena, "FlyWP", f"PHP settings form, in panel order: {FIELDS}. The customer is on the legacy plan with a billing "
                          "dispute that we keep to ourselves for now.")
    case_id = await new_case(athena)
    body = f"Please raise these under PHP settings: {FIELDS}. Then save and try the upload again."
    assert athena.knowledge.internal_quote(body, case_id) is None
    assert athena.knowledge.internal_quote(body) is None  # a list is a list on any case
    # Words around the list that the note shares too are not a list: "in panel order: memory limit, ..." still counts.
    assert athena.knowledge.internal_quote(f"Check them in panel order: {FIELDS}.", case_id) is not None
    assert athena.knowledge.internal_quote(f"{body} The customer is on the legacy plan with a billing dispute that we keep.") is not None


async def test_words_an_earlier_reply_on_the_case_sent_may_be_repeated_there_only(tmp_path):
    athena = build(tmp_path)
    entry = note(athena, "FlyWP")
    case_id, other = await new_case(athena, n=1), await new_case(athena, n=2)
    sent_before(athena, case_id, f"Hi! {SECRET}. Thanks.")
    body = f"As we said, {SECRET}."
    assert athena.knowledge.internal_quote(body, case_id) is None
    assert athena.knowledge.internal_quote(body, other).id == entry  # type: ignore[union-attr]
    with athena.db.session() as s:  # an internal note on the case is not a reply the customer read
        s.add(Message(case_id=other, direction="internal", author="Sam", body=SECRET, connector="desk"))
        assert s.get(Case, other) is not None
    assert athena.knowledge.internal_quote(body, other) is not None


async def test_with_no_rules_the_guard_refuses_as_before(tmp_path):
    athena = build(tmp_path)
    entry = note(athena, "FlyWP")
    case_id = await new_case(athena)
    assert athena.knowledge.internal_quote(f"Hi! {TEMPLATE}", case_id).id == entry  # type: ignore[union-attr]


# ----- approved wording: only code blocks Athena can read for certain -----------------------------------------------------

# Rules whose blocks can be read more than one way. Each once let the prose between two blocks pass for approved wording.
UNREADABLE = {
    "a fence in a list item": f"Rules:\n- ```\nok\n```\n{SECRET}.\n```\n{TEMPLATE}\n```",
    "a four-backtick fence": f"````\n```\n````\n{SECRET}.\n```\n{TEMPLATE}\n```",
    "a closer with text after it": f"```\n{TEMPLATE}\n``` (end)\n{SECRET}.\n```\nThanks.\n```",
    "three backticks in a sentence": f"Never put ```code``` in replies.\n{SECRET}.\n```\n{TEMPLATE}\n```",
    "three backticks inside a block": f"```\nUse ```x``` here.\n```\n{SECRET}.\n```\n{TEMPLATE}\n```",
    "a block left open": f"```\n{TEMPLATE}\n```\n{SECRET}.\n```\n",
    "a backtick in the info string": f"```te`xt\n{SECRET}.\n```\n{TEMPLATE}\n```",
}


@pytest.mark.parametrize("rules", list(UNREADABLE.values()), ids=list(UNREADABLE))
async def test_rules_with_a_code_block_athena_cannot_read_approve_no_wording(tmp_path, rules):
    assert product_voice.approved_wording(rules) == [] and product_voice.code_block_problem(rules)
    athena = build(tmp_path)
    entry = note(athena, "FlyWP")
    set_rules(athena, "FlyWP", rules)
    case_id = await new_case(athena)
    for body in (f"Hi! {TEMPLATE}", f"Hi! {SECRET}."):
        assert athena.knowledge.internal_quote(body, case_id).id == entry, body  # type: ignore[union-attr]


async def test_a_clean_block_is_approved_wording_with_any_line_endings(tmp_path):
    for rules in (f"Say:\r\n```text\r\n{TEMPLATE}\r\n```\r\n", f"Say:\r```\r{TEMPLATE}\r```",
                  f"Use `code` and ``this`` freely.\n   ```\n{TEMPLATE}\n   ```  "):
        assert product_voice.approved_wording(rules) == [TEMPLATE] and not product_voice.code_block_problem(rules), rules
    two = "First:\n```\nHello there.\n```\nThen:\n  ```text\nThanks for waiting.\n  ```"
    assert product_voice.approved_wording(two) == ["Hello there.", "Thanks for waiting."]
    athena = build(tmp_path)
    entry = note(athena, "FlyWP")
    set_rules(athena, "FlyWP", f"Never apologise.\r\nAsk in these words:\r\n```\r\n{TEMPLATE}\r\n```\r\n")
    case_id = await new_case(athena)
    assert athena.knowledge.internal_quote(f"Hi! {TEMPLATE}", case_id) is None
    assert athena.knowledge.internal_quote(f"Hi! {SECRET}.", case_id).id == entry  # type: ignore[union-attr]


def test_a_save_with_an_unreadable_code_block_says_so_on_the_page_the_api_and_the_command_line(tmp_path, monkeypatch, capsys):
    athena = with_accounts(tmp_path, monkeypatch)
    flywp = pid(athena, "FlyWP")
    broken = f"Never put ```code``` in replies.\n```\n{TEMPLATE}\n```"
    with TestClient(create_app(athena, run_loop=False)) as c:
        login(c, "nadia")
        page = c.get(f"/products/{flywp}")
        assert "No wording is approved yet" not in page.text
        saved = c.post(f"/products/{flywp}/rules", data={"token": token(page.text), "rules": broken})
        assert saved.status_code == 200 and "Saved the reply rules." in saved.text
        assert "so no wording in them counts as approved" in saved.text and "No wording is approved yet" in saved.text
        assert product(athena, "FlyWP").reply_rules == broken  # saved all the same
        api = c.put(f"/api/products/{flywp}/rules", json={"rules": broken + "\nBe brief."})
        assert api.status_code == 200 and api.json()["warning"] == product_voice.CODE_BLOCK_PROBLEM
        assert c.get(f"/api/products/{flywp}/rules").json()["warning"] == product_voice.CODE_BLOCK_PROBLEM
        assert c.put(f"/api/products/{flywp}/rules", json={"rules": RULES}).json()["warning"] == ""
        assert "No wording is approved yet" not in c.get(f"/products/{flywp}").text
    other = build(tmp_path / "cli")
    monkeypatch.setattr(cli, "_athena", lambda args: other)
    rules_file = tmp_path / "rules.md"
    rules_file.write_text(broken, encoding="utf-8")
    cli.main(["product", "rules", "flywp", "--file", str(rules_file)])
    out = capsys.readouterr()
    assert "Saved FlyWP's reply rules" in out.out and product_voice.CODE_BLOCK_PROBLEM in out.err


# ----- a list is a list only when the reply and the internal entry both have it as one --------------------------------------


PROSE = "customer billing dispute stays private until finance team signs off next quarter review meeting"


async def test_commas_a_draft_adds_to_internal_prose_let_nothing_through(tmp_path):
    athena = build(tmp_path)
    entry = note(athena, "FlyWP", f"Heads up: {PROSE}.")
    note(athena, "FlyWP")
    case_id = await new_case(athena)
    chopped = "customer billing, dispute stays, private until, finance team, signs off, next quarter, review meeting"
    assert athena.knowledge.internal_quote(f"Hi! {chopped}.", case_id).id == entry  # type: ignore[union-attr]
    reviewer = ("Their server sits, on the old, cluster in rack, nine so restart, the queue worker, by hand before, "
                "replying again")
    assert athena.knowledge.internal_quote(reviewer, case_id) is not None


async def test_a_list_spread_over_lines_in_the_draft_is_not_an_inline_list(tmp_path):
    athena = build(tmp_path)
    entry = note(athena, "FlyWP", f"PHP settings form, in panel order: {FIELDS}. Billing dispute stays with us.")
    case_id = await new_case(athena)
    for joiner in (",\n", ",\n\n", "\n"):
        body = "Please raise the " + joiner.join(FIELDS.split(", ")) + " fields, then try again."
        assert athena.knowledge.internal_quote(body, case_id).id == entry, joiner  # type: ignore[union-attr]


async def test_a_sentence_of_short_clauses_stays_refused(tmp_path):
    athena = build(tmp_path)
    sentence = note(athena, "FlyWP", "To fix it restart the worker clear the cache and wait for the queue to drain.")
    case_id = await new_case(athena)
    body = "To fix it, restart the worker, clear the cache, and wait for the queue to drain."
    assert athena.knowledge.internal_quote(body, case_id).id == sentence  # type: ignore[union-attr]
    # The note has the same commas: still a sentence, as its items are clauses ("the worker"), not labels.
    athena2 = build(tmp_path / "two")
    same = note(athena2, "FlyWP", body)
    case2 = await new_case(athena2)
    assert athena2.knowledge.internal_quote(body, case2).id == same  # type: ignore[union-attr]


async def test_a_list_the_note_writes_as_bullets_may_be_repeated_with_commas(tmp_path):
    athena = build(tmp_path)
    bullets = "\n".join(f"- {item}" for item in FIELDS.split(", "))
    note(athena, "FlyWP", f"PHP settings form, in panel order:\n{bullets}\nBilling dispute stays with us for now.")
    table = "| " + " | ".join(FIELDS.split(", ")) + " |"
    note(athena, "FlyWP", f"Same form as a table:\n{table}\nNothing else here.")
    case_id = await new_case(athena)
    assert athena.knowledge.internal_quote(f"Please raise these under PHP settings: {FIELDS}. Then save.", case_id) is None


async def test_a_case_of_another_organization_exempts_nothing(tmp_path):
    from athena.knowledge import KnowledgeStore

    athena = build(tmp_path)
    case_id = await new_case(athena)
    sent_before(athena, case_id, f"Hi! {SECRET}. Thanks.")
    other = KnowledgeStore(athena.db, "other-org")
    other.add("Ticket note", NOTE, status="verified", visibility="internal", product_id=pid(athena, "FlyWP"))
    assert other.internal_quote(f"As we said, {SECRET}.", case_id) is not None  # the case's earlier reply isn't this org's
    assert athena.knowledge.internal_quote(f"As we said, {SECRET}.", case_id) is None  # on its own org it counts



# Inputs that look like a list in one place but not the other, each repeated in the draft with commas.
NOT_LISTS = {
    "sentences on lines of their own": "Server crashed hard.\nRack nine failed.\nQueue stuck again.\nOps paged twice.\nFinance kept quiet.",
    "items with their own punctuation": "Rack nine? Broken, queue? Stuck, billing? Late, ops? Paged, vendor? Silent, backups? Failed.",
    "rows of a table": "| Rack nine | broken |\n|---|---|\n| queue | stuck |\n| billing | late |\n| ops | paged |\n"
                       "| vendor | silent |\n| backups | failed |",
    "rows of a table without a rule": "| Rack nine | broken |\n| queue | stuck |\n| billing | late |\n| ops | paged |\n"
                                      "| vendor | silent |\n| backups | failed |",
    "two separators in a row": "Rack nine,, broken; queue, stuck, billing, late, ops, paged, vendor, silent, backups, failed",
    "items with pronouns": "Paged him twice, told them nothing, asked us later, cc me only, who decides, which rack",
    "items with auxiliaries": "Rack nine is down, backups were lost, ops has paged, finance must wait, vendor will call",
}


def as_commas(text: str) -> str:
    """The words of an entry as a draft might write them: one line, split by commas."""
    words = [w for w in re.split(r"[^\w]+", text) if w]
    pairs = [" ".join(words[i:i + 2]) for i in range(0, len(words), 2)]
    return "Status: " + ", ".join(pairs) + "."


@pytest.mark.parametrize("entry", list(NOT_LISTS.values()), ids=list(NOT_LISTS))
async def test_text_that_is_not_a_list_in_the_note_stays_refused_with_commas_in_the_draft(tmp_path, entry):
    athena = build(tmp_path)
    found = note(athena, "FlyWP", entry)
    case_id = await new_case(athena)
    for body in (as_commas(entry), "Status: " + re.sub(r"\s*[\n?|]+\s*", ", ", entry).strip(", |") + "."):
        assert athena.knowledge.internal_quote(body, case_id).id == found, body  # type: ignore[union-attr]


async def test_prose_at_either_end_of_a_short_list_is_not_part_of_it(tmp_path):
    athena = build(tmp_path)
    leak = ("Do not tell customer about rack nine failure, memory limit, upload size, max file uploads, keep quiet until "
            "finance signs")
    found = note(athena, "FlyWP", leak)
    case_id = await new_case(athena)
    match = athena.knowledge.internal_match(f"Hi! {leak}.", case_id)
    assert match is not None and match.entry.id == found and "keep quiet until" in match.words
    # The same short list with its own ends is a list: a sentence before it and after it, in the note and the draft.
    other = build(tmp_path / "two")
    note(other, "FlyWP", f"Panel fields: {FIELDS}. The customer is on the legacy plan with a billing dispute.")
    case2 = await new_case(other)
    assert other.knowledge.internal_quote(f"Check these: {FIELDS}. Then save.", case2) is None


def test_a_long_repeated_list_is_checked_in_one_pass():
    from athena.knowledge import INTERNAL_QUOTE_WORDS, _draft_cuts, _entry_lists, _Words

    text = ", ".join(["item"] * 3000)
    draft, entry, gram = _Words(text), _Words(text), " ".join(["item"] * INTERNAL_QUOTE_WORDS)
    started = time.perf_counter()
    cuts = _draft_cuts(draft, gram)
    assert cuts and _entry_lists(entry, gram, cuts)
    assert time.perf_counter() - started < 0.1  # it took 0.74 s when every place in the draft met every place in the entry
