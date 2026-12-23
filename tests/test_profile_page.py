"""Your profile, Working hours and the C3 API (web/profile.py): nothing is set once. Gravatar lookups are stubbed; no
test touches the network."""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient
from sqlalchemy import select

from athena.access import set_user_inboxes, set_user_projects
from athena.db import AuditEvent, Product, TeamMember, now
from athena.identity import CLI
from athena.profile import get_profile, gravatar_hash, update_profile
from athena.runtime import Athena
from athena.web import profile as web_profile
from athena.web.app import create_app

from conftest import FakeClient, make_config

FAST = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
GOOD = "correct horse battery staple"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
HASH = "a" * 64


@pytest.fixture
def athena(tmp_path, monkeypatch) -> Athena:
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    a = Athena(make_config(tmp_path, features={"accounts": True}), client=FakeClient([]))
    a.accounts.hasher = FAST  # type: ignore[union-attr]
    return a


def person(athena: Athena, email: str, role: str, name: str):
    user, temp = athena.accounts.create(email=email, role=role, name=name, by=CLI)
    athena.accounts.change_password(user.id, temp, GOOD)
    return user


@pytest.fixture
def sam(athena):
    return person(athena, "sam@example.com", "engineer", "Sam Rivera")


def test_a_new_account_gets_the_installs_time_zone(tmp_path, monkeypatch):
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    a = Athena(make_config(tmp_path, features={"accounts": True}, timezone="Asia/Dhaka"), client=FakeClient([]))
    a.accounts.hasher = FAST  # type: ignore[union-attr]
    user = person(a, "ria@example.com", "engineer", "Ria")
    assert a.accounts.get(user.id).profile == {"timezone": "Asia/Dhaka"}  # stored, not just a default
    assert get_profile(a.db, user.id).timezone == "Asia/Dhaka"
    update_profile(a.db, user.id, by=user.id, timezone="Europe/Berlin")
    assert get_profile(a.db, user.id).timezone == "Europe/Berlin"  # their own choice wins from then on


@pytest.fixture
def gravatar(monkeypatch):
    calls: list[str] = []
    answer = {"hash": HASH}

    async def fake(url: str, **_: Any) -> str:
        calls.append(url)
        return answer["hash"]

    monkeypatch.setattr(web_profile, "resolve_gravatar", fake)
    return {"calls": calls, "answer": answer}


@pytest.fixture
def client(athena, sam):
    with TestClient(create_app(athena, run_loop=False)) as c:
        assert c.post("/login", data={"email": "sam@example.com", "password": GOOD}, follow_redirects=False).status_code == 303
        yield c


def token(client: TestClient, path: str = "/account/profile") -> str:
    return client.get(path).text.split('name="token" value="', 1)[1].split('"', 1)[0]


def product(athena: Athena, name: str, **settings: Any) -> Product:
    athena.products.sync([name])
    p = next(x for x in athena.products.all() if x.name == name)
    with athena.db.session() as s:
        s.get(Product, p.id).settings = settings
    return athena.products.get(p.id)


# ----- the page -----------------------------------------------------------------------------------------------------------


def test_profile_page_shows_every_choice_and_the_shell_links_to_it(client, athena, sam):
    html = client.get("/account/profile").text
    for words in ("Your profile", "Nothing here is set once", "Where your photo comes from", "From Gravatar (sam@example.com)",
                  "Gravatar profile URL", "Upload a photo", "About you", "Managed by your admin", "Everything you set up can be changed",
                  "Mon–Fri 09:00–17:30 · briefing at 08:45", "Athena sends my replies: Off", "Products you can see",
                  'href="/account/hours"', 'href="/account/calendar"', 'href="/account#password"'):
        assert words in html, words
    assert 'href="/account/profile"' in client.get("/").text, "the avatar menu links to Your profile"
    assert "personal Gmail" not in html, "the audit dropped the Gmail example"


def test_about_you_saves_from_the_form_and_from_autosave(client, athena, sam):
    t = token(client)
    r = client.post("/account/profile", data={"token": t, "section": "about", "name": "Sam R.", "title": "Support engineer, Klasio",
                                              "phone": "+49 30 1234", "timezone": "Europe/Berlin"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/account/profile?done=about#about"
    p = get_profile(athena.db, sam.id)
    assert (p.title, p.phone, p.timezone) == ("Support engineer, Klasio", "+49 30 1234", "Europe/Berlin")
    assert athena.accounts.get(sam.id).name == "Sam R."
    r = client.post("/account/profile", data={"token": t, "section": "about", "name": "Sam Rivera", "title": "Lead-in-training",
                                              "timezone": "Asia/Dhaka"}, headers={"Accept": "application/json"})
    assert r.json() == {"ok": True, "message": "Saved"} and get_profile(athena.db, sam.id).timezone == "Asia/Dhaka"
    r = client.post("/account/profile", data={"token": t, "section": "about", "name": " ", "timezone": "UTC"}, headers={"Accept": "application/json"})
    assert r.status_code == 422 and "name" in r.json()["error"]
    r = client.post("/account/profile", data={"token": t, "section": "about", "name": "Sam", "timezone": "Mars/Olympus"}, follow_redirects=False)
    assert "error=" in r.headers["location"]
    assert client.post("/account/profile", data={"token": "nope", "section": "about", "name": "x"}).status_code == 403
    with athena.db.session() as s:
        actions = [a.action for a in s.scalars(select(AuditEvent).where(AuditEvent.actor == sam.id))]
    assert "profile.updated" in actions and "user.updated" in actions


def test_notifications_follow_the_hello_athena_dm(client, athena, sam):
    assert "say “Hello Athena” to the bot" in client.get("/account/profile").text
    with athena.db.session() as s:
        s.add(TeamMember(principal_id=sam.id, surface="slack", connector="slack", chat_user_id="U1", dm_channel="D1", opted_in_at=now()))
    html = client.get("/account/profile").text
    assert "Important only · in your Slack DM" in html and 'name="level"' in html
    r = client.post("/account/profile", data={"token": token(client), "section": "notify", "level": "briefing"}, follow_redirects=False)
    assert r.status_code == 303
    with athena.db.session() as s:
        assert s.scalars(select(TeamMember)).first().notify_level == "briefing"
    assert get_profile(athena.db, sam.id).notify["level"] == "briefing"
    bad = client.post("/account/profile", data={"token": token(client), "section": "notify", "level": "loud"}, headers={"Accept": "application/json"})
    assert bad.status_code == 422


def test_auto_send_choice_is_capped_by_the_admin_and_the_projects(client, athena, sam):
    t = token(client)

    def choose(mode: str) -> Any:
        return client.post("/account/profile", data={"token": t, "section": "autosend", "auto_send": mode}, headers={"Accept": "application/json"})

    assert choose("routine").status_code == 422, "no project allows it yet"
    klasio = product(athena, "Klasio", auto_send="routine")
    set_user_projects(athena.db, sam.id, [klasio.id], by="test")
    assert choose("all").json()["error"].startswith("your products allow at most")
    assert choose("routine").json()["ok"] is True and get_profile(athena.db, sam.id).auto_send == "routine"
    html = client.get("/account/profile").text
    assert "Athena sends my replies: Routine only" in html and "Allowed by your admin" in html
    update_profile(athena.db, sam.id, by="admin", auto_send_permitted=False)
    assert "hasn't allowed" in choose("routine").json()["error"]
    assert choose("off").json()["ok"] is True
    assert "Not allowed yet" in client.get("/account/profile").text


def test_projects_you_can_see_with_their_inboxes(client, athena, sam):
    klasio, dokan = product(athena, "Klasio"), product(athena, "Dokan")
    set_user_projects(athena.db, sam.id, [klasio.id, dokan.id], by="test")
    html = client.get("/account/profile").text
    assert "Klasio" in html and "Dokan" in html and "Every inbox of this product" in html
    set_user_inboxes(athena.db, sam.id, ["desk"], by="test")
    assert "Inboxes: desk" in client.get("/account/profile").text


# ----- the photo ----------------------------------------------------------------------------------------------------------


def test_photo_from_gravatar_unless_the_admin_turned_lookups_off(client, athena, sam):
    t = token(client)
    url = web_profile.avatar_url(athena.accounts.get(sam.id), get_profile(athena.db, sam.id), athena.accounts.settings())
    assert url and gravatar_hash("sam@example.com") in url, "Gravatar from the sign-in email by default"
    athena.accounts.update_settings({"gravatar_lookup": False}, by=CLI)
    html = client.get("/account/profile").text
    assert "turned off Gravatar lookups" in html
    r = client.post("/account/profile/photo", data={"token": t, "avatar_source": "gravatar"}, follow_redirects=False)
    assert "error=" in r.headers["location"]
    r = client.post("/account/profile/photo", data={"token": t, "avatar_source": "initials"}, follow_redirects=False)
    assert r.headers["location"] == "/account/profile?done=photo#photo" and get_profile(athena.db, sam.id).avatar_source == "initials"


def test_a_pasted_gravatar_link_is_looked_up_once(client, athena, sam, gravatar):
    t = token(client)
    r = client.post("/account/profile/photo", data={"token": t, "avatar_source": "gravatar_url", "gravatar_url": "https://gravatar.com/samr"},
                    follow_redirects=False)
    assert r.headers["location"] == "/account/profile?done=photo#photo" and gravatar["calls"] == ["https://gravatar.com/samr"]
    p = get_profile(athena.db, sam.id)
    assert (p.avatar_source, p.gravatar_url, p.gravatar_hash) == ("gravatar_url", "https://gravatar.com/samr", HASH)
    assert f"https://gravatar.com/avatar/{HASH}" in client.get("/account/profile").text
    assert "Linked to gravatar.com/samr" in client.get("/account/profile").text
    gravatar["answer"]["hash"] = ""
    r = client.post("/account/profile/photo", data={"token": t, "avatar_source": "gravatar_url", "gravatar_url": "https://gravatar.com/other"},
                    follow_redirects=False)
    assert r.headers["location"] == "/account/profile?done=photo-unresolved#photo"
    assert "Gravatar didn't answer" in client.get("/account/profile?done=photo-unresolved").text
    r = client.post("/account/profile/photo", data={"token": t, "avatar_source": "gravatar_url", "gravatar_url": "https://evil.example/x"},
                    follow_redirects=False)
    assert "error=" in r.headers["location"] and len(gravatar["calls"]) == 2, "a non-Gravatar link is refused before any lookup"


def test_resolve_gravatar_reads_avatar_links_and_profile_json():
    assert asyncio.run(web_profile.resolve_gravatar(f"https://gravatar.com/avatar/{'b' * 32}")) == "b" * 32

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/samr.json":
            return httpx.Response(200, json={"entry": [{"hash": "C" * 32, "thumbnailUrl": "x"}]})
        if request.url.path == "/newapi.json":
            return httpx.Response(200, json={"entry": [{"thumbnailUrl": f"https://0.gravatar.com/avatar/{'d' * 64}"}]})
        return httpx.Response(404)

    t = httpx.MockTransport(handler)
    assert asyncio.run(web_profile.resolve_gravatar("https://gravatar.com/samr", transport=t)) == "c" * 32
    assert asyncio.run(web_profile.resolve_gravatar("https://en.gravatar.com/newapi", transport=t)) == "d" * 64
    assert asyncio.run(web_profile.resolve_gravatar("https://gravatar.com/nobody", transport=t)) == ""

    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("slow")

    assert asyncio.run(web_profile.resolve_gravatar("https://gravatar.com/samr", transport=httpx.MockTransport(down))) == ""


def test_upload_a_photo_served_only_to_signed_in_people(client, athena, sam, tmp_path):
    t = token(client)
    r = client.post("/account/profile/photo", data={"token": t, "avatar_source": "upload"}, files={"photo": ("me.png", PNG, "image/png")},
                    follow_redirects=False)
    assert r.headers["location"] == "/account/profile?done=photo#photo"
    p = get_profile(athena.db, sam.id)
    assert p.avatar_source == "upload" and p.avatar_path.startswith("avatars/") and p.avatar_path.endswith(".png")
    assert (tmp_path / p.avatar_path).read_bytes() == PNG
    got = client.get(f"/account/avatar/{sam.id}")
    assert got.status_code == 200 and got.content == PNG and got.headers["content-type"] == "image/png"
    assert got.headers["x-content-type-options"] == "nosniff" and got.headers["cache-control"] == "private, no-cache"
    assert client.get(f"/account/avatar/{sam.id}", headers={"If-None-Match": got.headers["etag"]}).status_code == 304
    assert f'src="/account/avatar/{sam.id}"' in client.get("/account/profile").text
    with TestClient(create_app(athena, run_loop=False)) as anon:
        assert anon.get(f"/account/avatar/{sam.id}").status_code == 401

    for name, data, words in (("big.png", PNG + b"\x00" * 1_000_000, "larger than 1 MB"), ("page.png", b"<svg onload=alert(1)>", "PNG, JPG or WebP")):
        r = client.post("/account/profile/photo", data={"token": t, "avatar_source": "upload"}, files={"photo": (name, data, "image/png")},
                        headers={"Accept": "application/json"})
        assert r.status_code == 422 and words in r.json()["error"]
    webp = b"RIFF\x10\x00\x00\x00WEBPVP8 " + b"\x00" * 16
    client.post("/account/profile/photo", data={"token": t, "avatar_source": "upload"}, files={"photo": ("me.webp", webp, "image/webp")})
    p = get_profile(athena.db, sam.id)
    assert p.avatar_path.endswith(".webp") and not (tmp_path / p.avatar_path.replace(".webp", ".png")).exists(), "the old file is replaced"
    client.post("/account/profile/photo", data={"token": t, "avatar_source": "gravatar"})
    r = client.post("/account/profile/photo", data={"token": t, "avatar_source": "upload"}, follow_redirects=False)
    assert r.headers["location"] == "/account/profile?done=photo#photo", "switch back to the uploaded photo without uploading again"
    assert client.get("/account/avatar/nobody").status_code == 404


# ----- working hours -------------------------------------------------------------------------------------------------------


def test_hours_page_saves_days_weekends_and_briefing(client, athena, sam):
    html = client.get("/account/hours").text
    assert "Working hours" in html and "Enable working hours" in html and "42.5 h a week · Mon–Fri" in html
    with athena.db.session() as s:
        s.add(TeamMember(principal_id=sam.id, surface="slack", connector="slack", chat_user_id="U1", dm_channel="D1", opted_in_at=now()))
    t = token(client, "/account/hours")
    days = ["mon", "tue", "wed", "thu", "sat"]
    r = client.post("/account/hours", data={"token": t, "schedule_form": "1", "hours_enabled": "on", "timezone": "Asia/Dhaka", "day": days,
                                            **{f"{d}.start": "10:00" for d in days}, **{f"{d}.end": "18:00" for d in days[:4]},
                                            "sat.end": "14:00", "briefing_lead": "30"}, follow_redirects=False)
    assert r.headers["location"] == "/account/hours?done=hours"
    p = get_profile(athena.db, sam.id)
    assert p.days == ["mon", "tue", "wed", "thu"] and p.weekends and p.weekend_days == ["sat"] and p.briefing_at == "09:30"
    assert p.weekly_hours() == 36.0
    with athena.db.session() as s:
        m = s.scalars(select(TeamMember)).first()
    assert (m.timezone, m.work_days, m.work_start, m.work_end, m.briefing_time) == ("Asia/Dhaka", [0, 1, 2, 3, 5], "10:00", "18:00", "09:30")
    assert "Mon–Thu 10:00–18:00 · Sat 10:00–14:00 · briefing at 09:30" in client.get("/account/profile").text
    r = client.post("/account/hours", data={"token": t, "schedule_form": "1", "hours_enabled": "on", "timezone": "UTC"},
                    headers={"Accept": "application/json"})
    assert r.status_code == 422 and "day you work" in r.json()["error"]
    r = client.post("/account/hours", data={"token": t, "schedule_form": "1", "hours_enabled": "on", "timezone": "UTC", "day": ["mon"],
                                            "mon.start": "09:00", "mon.end": "09:00"}, headers={"Accept": "application/json"})
    assert r.status_code == 422
    # the form from before round 6 (a tab left open) still saves
    r = client.post("/account/hours", data={"token": t, "timezone": "UTC", "days": ["mon"], "start": "09:00", "end": "17:00"},
                    follow_redirects=False)
    assert r.status_code == 303 and get_profile(athena.db, sam.id).working_days() == ["mon"]


def test_hours_partial_is_shared(athena):
    from fastapi import FastAPI
    from fastapi.templating import Jinja2Templates

    from athena.profile import Profile
    from athena.web import ui
    from athena.web.hours import hours_fields

    templates = Jinja2Templates(directory=str(ui.__file__).rsplit("/", 1)[0] + "/templates")
    ui.install(FastAPI(), athena, templates, require=lambda request: None)
    html = templates.env.get_template("_hours_fields.html").render(**hours_fields(athena, Profile(weekends=True, weekend_days=["sun"])))
    for name in ('name="timezone"', 'name="day" value="mon" checked', 'name="hours_enabled"', 'name="day" value="sun" checked',
                 'name="sun.start" value="10:00"', 'name="briefing_lead"', "46.5 h a week · Sun–Fri"):
        assert name in html, name


def test_summaries():
    from athena.profile import Profile

    assert web_profile.days_text(["mon", "tue", "wed", "thu", "fri"]) == "Mon–Fri"
    assert web_profile.days_text(["mon", "wed", "fri"]) == "Mon, Wed, Fri"
    assert web_profile.days_text(["sat", "sun"]) == "Sat, Sun"
    assert web_profile.days_text([]) == "no days"
    assert web_profile.weekly_text(Profile()) == "42.5 h a week · Mon–Fri"
    assert web_profile.weekly_text(Profile(hours_enabled=False)) == "Working hours off"
    assert web_profile.photo_type(PNG) == "png" and web_profile.photo_type(b"\xff\xd8\xff\xe0") == "jpg" and web_profile.photo_type(b"GIF8") is None
    assert ("Asia/Dhaka", "Asia/Dhaka · UTC+06:00") in web_profile.timezone_options()


# ----- C3: GET / PUT /api/me/profile ---------------------------------------------------------------------------------------


def test_api_profile_get_and_put(client, athena, sam, gravatar):
    body = client.get("/api/me/profile").json()
    assert body["name"] == "Sam Rivera" and body["email"] == "sam@example.com" and body["initials"] == "SR"
    assert body["avatar_url"].startswith("https://gravatar.com/avatar/") and "avatar_path" not in body
    assert body["auto_send"] == "off" and body["auto_send_permitted"] is True and body["weekly_hours"] == 42.5
    assert body["calendar"] == {"remind_minutes": 10, "block_meetings": True, "busy_only": False} and body["calendar_sources"] == []

    r = client.put("/api/me/profile", json={"title": "Support engineer", "timezone": "Europe/Lisbon", "hours": {"start": "08:00", "end": "16:00"},
                                            "weekends": True, "weekend_days": ["sun"], "calendar": {"remind_minutes": 5}, "name": "Sam Rivera-Lee"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["title"] == "Support engineer" and body["hours"] == {"start": "08:00", "end": "16:00"} and body["calendar"]["remind_minutes"] == 5
    assert body["name"] == "Sam Rivera-Lee" and body["initials"] == "SL"

    r = client.put("/api/me/profile", json={"gravatar_url": "https://gravatar.com/samr"})
    assert r.json()["avatar_source"] == "gravatar_url" and r.json()["avatar_url"] == f"https://gravatar.com/avatar/{HASH}?s=96&d=404"

    assert client.put("/api/me/profile", json={"auto_send_permitted": True}).status_code == 403
    assert client.put("/api/me/profile", json={"daily_send_cap": 500}).status_code == 403
    assert client.put("/api/me/profile", json={"avatar_path": "/etc/passwd"}).status_code == 422
    assert client.put("/api/me/profile", json={"timezone": "Nowhere/Land"}).status_code == 422
    assert client.put("/api/me/profile", json={"avatar_source": "upload"}).status_code == 422, "upload a photo first"
    assert client.put("/api/me/profile", json={"auto_send": "all"}).status_code == 422, "no project allows it"
    assert client.put("/api/me/profile", json={"notify": {"level": "loud"}}).status_code == 422
    assert client.put("/api/me/profile", json={"notify": {"level": "all"}}).json()["notify"]["level"] == "all"
    assert client.put("/api/me/profile", json={"calendar": {"remind_minutes": 3}}).status_code == 422


def test_api_profile_needs_a_signed_in_account(athena, sam):
    with TestClient(create_app(athena, run_loop=False)) as c:
        assert c.get("/api/me/profile").status_code == 401
        assert c.put("/api/me/profile", json={"title": "x"}).status_code == 401


def test_without_accounts_there_is_no_profile_page(tmp_path):
    a = Athena(make_config(tmp_path), client=FakeClient([]))
    with TestClient(create_app(a, run_loop=False)) as c:
        assert c.get("/account/profile", auth=("lead", "lead-token")).status_code == 404
        assert c.get("/knowledge", auth=("lead", "lead-token")).status_code == 200
