"""The redesign's shared people contract: profile, temporary password expiry, projects and inboxes per person,
and per-project auto-send."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

import pytest
from argon2 import PasswordHasher

from athena import access as access_mod
from athena.accounts import AccountError, principal_of
from athena.db import Case
from athena.db_accounts import User
from athena.products import auto_send_mode
from athena.profile import (
    Profile,
    ProfileError,
    avatar_url,
    effective_auto_send,
    get_profile,
    gravatar_hash,
    initials,
    mark_onboarding,
    update_profile,
)
from athena.runtime import Athena
from athena.scope import scope_for

from conftest import FakeClient, make_config, message_event

FAST = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
PW = "correct horse battery staple"


@pytest.fixture
def athena(tmp_path, monkeypatch):
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    cfg = make_config(tmp_path, features={"accounts": True, "team_scope": True}, products=["Klasio", "Dokan"])
    a = Athena(cfg, client=FakeClient([]))
    a.accounts.hasher = FAST
    return a


def _case(a: Athena, case_id: str) -> Case:
    with a.db.session() as s:
        case = s.get(Case, case_id)
        s.expunge(case)
        return case


def _person(a: Athena, email: str, role: str = "support_engineer"):
    user, temp = a.accounts.create(email=email, role=role, by="test")
    a.accounts.change_password(user.id, temp, PW)
    return user


# ----- profile -----------------------------------------------------------------------------------


def test_profile_defaults_and_updates(athena):
    sam = _person(athena, "sam@example.com")
    p = get_profile(athena.db, sam.id)
    assert p.auto_send == "off" and p.days == ["mon", "tue", "wed", "thu", "fri"] and not p.weekends
    assert p.weekly_hours() == 42.5
    p = update_profile(athena.db, sam.id, by=sam.id, timezone="Asia/Dhaka", weekends=True, weekend_days=["sat", "sunday"],
                       weekend_hours={"start": "10:00", "end": "13:00"}, hours={"start": "09:00", "end": "17:00"})
    assert p.timezone == "Asia/Dhaka" and p.weekend_days == ["sat", "sun"] and p.weekly_hours() == 46.0
    # stored on the account, other fields untouched
    with athena.db.session() as s:
        u = s.get(User, sam.id)
        assert u.profile["timezone"] == "Asia/Dhaka" and u.email == "sam@example.com"


@pytest.mark.parametrize("changes", [{"timezone": "Mars/Base"}, {"hours": {"start": "9", "end": "17:00"}},
                                     {"hours": {"start": "09:00", "end": "09:00"}}, {"auto_send": "everything"},
                                     {"nope": 1}, {"gravatar_url": "https://evil.example/x"}, {"daily_send_cap": 9999}])
def test_profile_refuses_bad_values(athena, changes):
    sam = _person(athena, "sam@example.com")
    with pytest.raises(ProfileError):
        update_profile(athena.db, sam.id, by=sam.id, **changes)


def test_on_shift_uses_their_time_zone_and_weekends():
    p = Profile.from_dict({"timezone": "Asia/Dhaka", "hours": {"start": "09:00", "end": "17:00"}})
    assert p.on_shift(datetime(2026, 11, 17, 4, 0))  # Tuesday 10:00 in Dhaka
    assert not p.on_shift(datetime(2026, 11, 17, 12, 0))  # 18:00 in Dhaka
    assert not p.on_shift(datetime(2026, 11, 21, 4, 0))  # Saturday, weekends off
    p = Profile.from_dict({"timezone": "Asia/Dhaka", "hours": {"start": "09:00", "end": "17:00"}, "weekends": True, "weekend_days": ["sat"]})
    assert p.on_shift(datetime(2026, 11, 21, 5, 0))  # Saturday 11:00 in Dhaka, inside 10:00-14:00
    night = Profile.from_dict({"hours": {"start": "22:00", "end": "06:00"}})
    assert night.on_shift(datetime(2026, 11, 17, 23, 30)) and night.on_shift(datetime(2026, 11, 17, 5, 0))


def test_onboarding_steps(athena):
    sam = _person(athena, "sam@example.com")
    mark_onboarding(athena.db, sam.id, "hours", by=sam.id)
    p = mark_onboarding(athena.db, sam.id, "crisp", by=sam.id, skipped=True)
    assert p.onboarding_done("hours") and p.onboarding["crisp"].startswith("skipped:")
    assert "hours" not in p.onboarding_left() and "slack" in p.onboarding_left()
    with pytest.raises(ProfileError):
        mark_onboarding(athena.db, sam.id, "teleport", by=sam.id)


def test_avatar_sources(athena):
    sam = _person(athena, "sam@example.com")
    settings = athena.accounts.settings()
    assert avatar_url(sam, Profile(), settings) == f"https://gravatar.com/avatar/{gravatar_hash('sam@example.com')}?s=96&d=404"
    assert avatar_url(sam, Profile(), settings.model_copy(update={"gravatar_lookup": False})) is None
    assert avatar_url(sam, Profile(avatar_source="initials"), settings) is None
    assert avatar_url(sam, Profile(avatar_source="upload", avatar_path="avatars/sam.png"), settings) == "/account/avatar/sam"
    linked = Profile(avatar_source="gravatar_url", gravatar_url="https://gravatar.com/avatar/" + "a" * 64)
    assert avatar_url(sam, linked, settings, size=40) == f"https://gravatar.com/avatar/{'a' * 64}?s=40&d=404"
    assert initials("Sam Rahman") == "SR" and initials("sam") == "S" and initials("") == "?"


# ----- auto-send ---------------------------------------------------------------------------------


def test_auto_send_is_the_lesser_of_project_and_person():
    assert auto_send_mode(None) == "off" and auto_send_mode({"auto_send": "bogus"}) == "off"
    assert effective_auto_send({"auto_send": "all"}, Profile(auto_send="routine")) == "routine"
    assert effective_auto_send({"auto_send": "routine"}, Profile(auto_send="all")) == "routine"
    assert effective_auto_send({}, Profile(auto_send="all")) == "off"
    assert effective_auto_send({"auto_send": "all"}, Profile()) == "off"
    assert effective_auto_send({"auto_send": "all"}, Profile(auto_send="all", auto_send_permitted=False)) == "off"


# ----- temporary passwords -----------------------------------------------------------------------


def test_temporary_password_expires_unused(athena):
    user, temp = athena.accounts.create(email="new@example.com", role="support_engineer", by="ada")
    assert athena.accounts.temp_password_age(athena.accounts.get(user.id)) < timedelta(minutes=1)
    with athena.db.session() as s:
        s.get(User, user.id).temp_password_at = datetime.utcnow() - timedelta(hours=73)
    result = athena.accounts.login("new@example.com", temp)
    assert not result.ok and result.reason == "temp_expired"
    # the Admin makes a new one: it works, and choosing a real password clears the clock
    temp2 = athena.accounts.reset_password(user.id, by="ada")
    assert athena.accounts.login("new@example.com", temp2).ok
    athena.accounts.change_password(user.id, temp2, PW)
    u = athena.accounts.get(user.id)
    assert u.temp_password_at is None and athena.accounts.temp_password_age(u) is None
    assert athena.accounts.login("new@example.com", PW).ok


def test_temp_password_hours_setting(athena):
    user, temp = athena.accounts.create(email="new@example.com", role="viewer", by="ada")
    athena.accounts.update_settings({"temp_password_hours": 1}, by="ada")
    with athena.db.session() as s:
        s.get(User, user.id).temp_password_at = datetime.utcnow() - timedelta(hours=2)
    assert athena.accounts.login("new@example.com", temp).reason == "temp_expired"


# ----- projects and inboxes ----------------------------------------------------------------------


def test_direct_projects_and_inboxes_narrow_scope(athena):
    sam = _person(athena, "sam@example.com")
    products = {p.slug: p.id for p in athena.products.all()}
    klasio = asyncio.run(athena.ingest(message_event("Klasio quiz broke", thread="t1", key="m1", product="Klasio"))).case_id
    dokan = asyncio.run(athena.ingest(message_event("Dokan 500", thread="t2", key="m2", product="Dokan"))).case_id
    principal = principal_of(athena.accounts.get(sam.id))
    assert not scope_for(principal).allows_case(_case(athena, klasio))

    athena.access.set_user_projects(sam.id, [products["klasio"]], by="ada")
    assert athena.access.user_projects(sam.id) == [products["klasio"]]
    scope = scope_for(principal)
    assert scope.allows_case(_case(athena, klasio)) and not scope.allows_case(_case(athena, dokan))
    assert [p.slug for p in athena.access.projects_for(principal)] == ["klasio"]

    # narrowed to an inbox the case didn't come through: hidden; the right inbox: shown
    connector = _case(athena, klasio).connector
    athena.access.set_user_inboxes(sam.id, ["some-other-inbox"], by="ada")
    assert not scope_for(principal).allows_case(_case(athena, klasio))
    athena.access.set_user_inboxes(sam.id, [connector], by="ada")
    assert scope_for(principal).allows_case(_case(athena, klasio))
    athena.access.set_user_inboxes(sam.id, [], by="ada")
    assert athena.access.user_inboxes(sam.id) == []

    with pytest.raises(AccountError):
        athena.access.set_user_projects(sam.id, ["prd_nope"], by="ada")
    assert access_mod.project_members(athena.db, products["klasio"]) == [sam.id]


def test_projects_for_without_team_scope(tmp_path, monkeypatch):
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    cfg = make_config(tmp_path, features={"accounts": True}, products=["Klasio", "Dokan"])
    a = Athena(cfg, client=FakeClient([]))
    a.accounts.hasher = FAST
    sam = _person(a, "sam@example.com")
    p = principal_of(a.accounts.get(sam.id))
    assert {x.slug for x in access_mod.projects_for(a.db, p, team_scope=False)} == {"klasio", "dokan"}
    klasio = next(x.id for x in a.products.all() if x.slug == "klasio")
    access_mod.set_user_projects(a.db, sam.id, [klasio], by="ada")
    assert [x.slug for x in access_mod.projects_for(a.db, p, team_scope=False)] == ["klasio"]

