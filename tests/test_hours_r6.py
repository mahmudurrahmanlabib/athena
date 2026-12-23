"""Working hours, round 6 ("Calendar needs to be dynamic"): any days of the week, each with one to three time ranges
(split and overnight shifts) and a place, an "Enable working hours" switch, profiles from before read into the new
schedule, and every reader (on shift, weekly hours, morning, the DM schedule, the streak, the chat tool, the editor on
/account/hours and /welcome/hours, an Admin's People page) on the new model."""

from __future__ import annotations

import re
from datetime import datetime, timedelta

import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient
from sqlalchemy import select

from athena import goals
from athena import morning as mornings
from athena.agent_setup import sync_team_member, week_summary
from athena.config import FEATURES
from athena.db import TeamMember, now
from athena.db_accounts import User
from athena.identity import CLI
from athena.profile import Profile, ProfileError, clean_schedule, days_label, get_profile, update_profile
from athena.runtime import Athena
from athena.team import TeamDesk, day_ranges, on_shift
from athena.tooling import ToolContext
from athena.web.app import create_app

from conftest import FakeClient, make_config

FAST = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
PW = "correct horse battery staple"
OLD = {"timezone": "Asia/Dhaka", "days": ["mon", "tue", "wed", "thu"], "hours": {"start": "10:00", "end": "18:00"},
       "weekends": True, "weekend_days": ["sat"], "weekend_hours": {"start": "10:00", "end": "14:00"}, "title": "Engineer",
       "briefing_at": "09:45", "auto_send": "routine"}


def week(**days: object) -> dict[str, object]:
    return clean_schedule(days)


def r(start: str, end: str) -> dict[str, str]:
    return {"start": start, "end": end}


@pytest.fixture
def athena(tmp_path, monkeypatch) -> Athena:
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    features = {name: True for name in FEATURES}
    features.pop("hybrid_search", None)  # needs an embeddings endpoint
    a = Athena(make_config(tmp_path, products=["Klasio"], features=features), client=FakeClient([]))
    a.accounts.hasher = FAST  # type: ignore[union-attr]
    for email, role, name in (("ada@example.com", "admin", "Ada Admin"), ("sam@example.com", "engineer", "Sam Rivera")):
        user, temp = a.accounts.create(email=email, role=role, name=name, by=CLI)  # type: ignore[union-attr]
        a.accounts.change_password(user.id, temp, PW)  # type: ignore[union-attr]
    return a


def uid(athena: Athena, who: str) -> str:
    return next(p.id for p in athena.identity.all() if p.email == f"{who}@example.com")


@pytest.fixture
def sam(athena):
    c = TestClient(create_app(athena, run_loop=False))
    c.__enter__()
    assert c.post("/api/auth/login", json={"email": "sam@example.com", "password": PW}).status_code == 200
    yield c
    c.__exit__(None, None, None)


def token(html: str) -> str:
    return re.search(r'name="token" value="([0-9a-f]+)"', html).group(1)


# ----- reading profiles saved before round 6 ----------------------------------------------------------------------------


def test_an_old_profile_is_read_into_the_schedule_without_losing_anything():
    p = Profile.from_dict(OLD)
    assert p.schedule == {d: {"ranges": [r("10:00", "18:00")], "location": ""} for d in ("mon", "tue", "wed", "thu")} | {
        "sat": {"ranges": [r("10:00", "14:00")], "location": ""}}
    assert p.hours_enabled and p.weekly_hours() == 4 * 8 + 4 and p.summary() == "36 h a week · Mon, Tue, Wed, Thu, Sat"
    # the old fields stay readable, and everything else is untouched
    assert (p.days, p.hours.start, p.weekends, p.weekend_days, p.weekend_hours.end) == (["mon", "tue", "wed", "thu"], "10:00", True, ["sat"], "14:00")
    assert (p.title, p.briefing_at, p.auto_send, p.timezone) == ("Engineer", "09:45", "routine", "Asia/Dhaka")
    assert Profile.from_dict(p.to_dict()) == p  # stable once written back
    # weekend days stored with the weekend switch off were never worked, and still aren't
    off = Profile.from_dict({**OLD, "weekends": False})
    assert "sat" not in off.schedule and off.weekly_hours() == 32
    assert Profile.from_dict({}).schedule == Profile().schedule and Profile().summary() == "42.5 h a week · Mon–Fri"
    assert Profile.from_dict({"days": "junk", "hours": "junk", "zone": "not a field"}).schedule == {}  # never raises on read


def test_an_old_profile_in_the_database_is_migrated_on_read_and_kept_on_write(athena):
    sam = uid(athena, "sam")
    with athena.db.session() as s:
        s.get(User, sam).profile = dict(OLD)
    assert get_profile(athena.db, sam).weekly_hours() == 36
    p = update_profile(athena.db, sam, by=sam, title="Senior engineer")  # an unrelated change writes the schedule too
    with athena.db.session() as s:
        stored = s.get(User, sam).profile
    assert stored["schedule"]["sat"] == {"ranges": [r("10:00", "14:00")], "location": ""} and stored["days"] == ["mon", "tue", "wed", "thu"]
    assert p.title == "Senior engineer" and p.briefing_at == "09:45" and p.weekly_hours() == 36


def test_old_fields_written_by_an_older_client_apply_to_the_schedule(athena):
    sam = uid(athena, "sam")
    update_profile(athena.db, sam, by=sam, schedule=week(mon=[r("09:00", "17:00")], tue={"ranges": [r("09:00", "17:00")], "location": "home"},
                                                         sun=[r("12:00", "16:00")]))
    p = update_profile(athena.db, sam, by=sam, days=["tue", "wed"], hours={"start": "08:00", "end": "16:00"})
    assert p.working_days() == ["tue", "wed", "sun"] and p.location_on("tue") == "home"  # Sunday and Tuesday's place stay
    assert [h.start for h in p.ranges_on("wed")] == ["08:00"]
    p = update_profile(athena.db, sam, by=sam, weekends=False)
    assert p.working_days() == ["tue", "wed"]
    with pytest.raises(ProfileError, match="pick at least one working day"):
        update_profile(athena.db, sam, by=sam, days=[])


# ----- any days, per-day ranges, split and overnight shifts --------------------------------------------------------------


@pytest.mark.parametrize("days, label", [(["tue", "wed", "thu", "fri", "sat"], "Tue–Sat"), (["sat", "sun"], "Sat, Sun"),
                                         (["fri", "sat", "sun", "mon"], "Fri–Mon"), (list("x"), "None"),
                                         (["mon", "wed", "fri"], "Mon, Wed, Fri"),
                                         (["mon", "tue", "wed", "thu", "fri", "sat", "sun"], "Every day")])
def test_any_combination_of_days(days, label):
    assert days_label(days) == label


def test_tuesday_to_saturday_with_saturday_from_home():
    sched = week(**{d: {"ranges": [r("11:00", "20:00")], "location": "Office"} for d in ("tue", "wed", "thu", "fri")},
                 saturday={"ranges": ["11:00-20:00"], "location": "home"})
    p = Profile(timezone="Asia/Dhaka", schedule=sched)
    assert p.working_days() == ["tue", "wed", "thu", "fri", "sat"] and p.weekly_hours() == 45
    assert p.summary() == "45 h a week · Tue–Sat"
    assert p.schedule_text() == "Tue–Fri 11:00–20:00 at the office · Sat 11:00–20:00 from home"
    assert p.on_shift(datetime(2026, 11, 21, 6, 0))  # Saturday 12:00 in Dhaka
    assert not p.on_shift(datetime(2026, 11, 16, 6, 0))  # Monday is a day off now
    assert not p.on_shift(datetime(2026, 11, 17, 4, 0))  # Tuesday 10:00, before 11:00


def test_split_and_overnight_shifts_on_shift_and_weekly_hours():
    p = Profile(schedule=week(mon=[r("09:00", "13:00"), r("14:00", "18:00")], fri=[r("22:00", "06:00")],
                              sun={"ranges": [r("08:00", "10:00"), r("12:00", "14:00"), r("16:00", "18:00")], "location": "Night desk"}))
    assert p.weekly_hours() == 8 + 8 + 6
    monday = datetime(2026, 11, 16)
    assert p.on_shift(monday.replace(hour=10)) and not p.on_shift(monday.replace(hour=13, minute=30))  # the lunch break
    assert p.on_shift(monday.replace(hour=17, minute=59)) and not p.on_shift(monday.replace(hour=18))
    assert p.on_shift(datetime(2026, 11, 20, 23, 0)) and p.on_shift(datetime(2026, 11, 21, 5, 59))  # Friday night into Saturday
    assert not p.on_shift(datetime(2026, 11, 21, 6, 0)) and not p.on_shift(datetime(2026, 11, 21, 23, 0))
    assert p.schedule_text() == ("Mon 09:00–13:00 and 14:00–18:00 · Fri 22:00–06:00 overnight · "
                                 "Sun 08:00–10:00, 12:00–14:00 and 16:00–18:00 at Night desk")
    w = week_summary(p)
    assert w["note"] == "3 days a week, 2 with a split shift" and [x["label"] for x in w["rows"]] == ["Mon", "Fri", "Sun"]
    assert w["rows"][2]["where"] == "Night desk"


def test_on_shift_follows_the_wall_clock_across_daylight_saving():
    p = Profile(timezone="America/New_York", schedule=week(mon=[r("09:00", "17:00")], sat=[r("22:00", "06:00")]))
    assert not p.on_shift(datetime(2026, 3, 2, 13, 30))  # 08:30 EST, before the change
    assert p.on_shift(datetime(2026, 3, 9, 13, 30))  # 09:30 EDT the Monday after clocks went forward
    assert p.on_shift(datetime(2026, 3, 8, 6, 30))  # Saturday's night shift at 01:30 EST, just before the jump
    assert p.on_shift(datetime(2026, 3, 8, 9, 30)) and not p.on_shift(datetime(2026, 3, 8, 10, 30))  # 05:30 / 06:30 EDT
    assert p.on_shift(datetime(2026, 11, 2, 14, 30)) and not p.on_shift(datetime(2026, 11, 2, 13, 30))  # EST again in November
    s = mornings.shift(p, datetime(2026, 3, 9, 13, 30))
    assert (s["start"], s["end"], s["on_shift"], s["next_change"]) == ("09:00", "17:00", True, "2026-03-09T21:00:00Z")


def test_morning_handles_split_shifts():
    p = Profile(timezone="UTC", schedule=week(tue=[r("09:00", "13:00"), r("14:00", "18:00")], wed={"ranges": [r("09:00", "17:00")], "location": "home"}))
    lunch = mornings.shift(p, datetime(2026, 11, 17, 13, 30))
    assert (lunch["on_shift"], lunch["start"], lunch["end"], lunch["next_change"]) == (False, "14:00", "18:00", "2026-11-17T14:00:00Z")
    assert lunch["ranges_today"] == ["09:00–13:00", "14:00–18:00"]
    assert mornings.shift(p, datetime(2026, 11, 18, 10, 0))["location"] == "home"
    # the break isn't the end of the shift: "since your last shift" is the day's last range
    assert mornings.last_shift_end(p, datetime(2026, 11, 17, 15, 0)) == datetime(2026, 11, 11, 17, 0)  # last Wednesday
    assert mornings.last_shift_end(p, datetime(2026, 11, 17, 19, 0)) == datetime(2026, 11, 17, 18, 0)


def test_hours_switched_off():
    p = Profile(hours_enabled=False)
    assert p.working_days() == [] and not p.on_shift(datetime(2026, 11, 17, 10, 0)) and p.weekly_hours() == 0
    assert p.summary() == "Working hours off" and p.schedule  # the days stay saved
    assert mornings.shift(p, datetime(2026, 11, 17, 10, 0))["works_today"] is False


@pytest.mark.parametrize("days, words", [
    ({"tue": [r("09:00", "13:00"), r("12:00", "17:00")]}, "Tuesday's 09:00–13:00 and 12:00–17:00 overlap"),
    ({"mon": [r("22:00", "06:00")], "tue": [r("05:00", "13:00")]}, "Monday's 22:00–06:00 runs into Tuesday's 05:00–13:00"),
    ({"mon": [r("05:00", "13:00")], "sun": [r("22:00", "06:00")]}, "Sunday's 22:00–06:00 runs into Monday's 05:00–13:00"),
    ({"wed": {"ranges": []}}, "Wednesday has no hours: add a start and an end, or turn Wednesday off"),
    ({"wed": [r("09:00", "10:00"), r("11:00", "12:00"), r("13:00", "14:00"), r("15:00", "16:00")]}, "3 is the most"),
    ({"thu": [r("25:00", "10:00")]}, "Thursday: '25:00' is not a time like 09:00"),
    ({"thu": [r("09:00", "")]}, "Thursday needs a start and an end"),
    ({"fri": [r("09:00", "09:00")]}, "can't start and end at the same time"),
    ({"funday": [r("09:00", "17:00")]}, "'funday' isn't a day of the week"),
])
def test_refusals_say_which_day_and_what_to_do(days, words):
    with pytest.raises(ProfileError, match=re.escape(words)):
        clean_schedule(days)


def test_touching_ranges_and_a_night_shift_before_a_late_start_are_fine():
    assert week(mon=[r("09:00", "13:00"), r("13:00", "17:00")])
    assert week(mon=[r("22:00", "06:00")], tue=[r("06:00", "10:00")])


def test_an_empty_week_needs_hours_off(athena):
    sam = uid(athena, "sam")
    with pytest.raises(ProfileError, match="turn working hours off"):
        update_profile(athena.db, sam, by=sam, schedule={})
    p = update_profile(athena.db, sam, by=sam, hours_enabled=False, schedule={})
    assert not p.hours_enabled and p.schedule == {}
    assert update_profile(athena.db, sam, by=sam, title="x").title == "x"  # other changes still save


# ----- everything that reads the hours -----------------------------------------------------------------------------------


def test_the_dm_schedule_follows_every_day(athena):
    sam = uid(athena, "sam")
    with athena.db.session() as s:
        s.add(TeamMember(principal_id=sam, surface="slack", connector="slack", chat_user_id="U1", dm_channel="D1", opted_in_at=now(),
                         setup={"weekend_hours": {"start": "10:00", "end": "12:00"}}))
    p = update_profile(athena.db, sam, by=sam, timezone="UTC", schedule=week(
        tue=[r("11:00", "20:00")], wed=[r("11:00", "20:00")], sat=[r("09:00", "13:00"), r("14:00", "18:00")], sun=[r("22:00", "04:00")]))
    assert sync_team_member(athena.db, sam, p) == 1
    with athena.db.session() as s:
        m = s.scalars(select(TeamMember)).one()
    assert m.work_days == [1, 2, 5, 6] and (m.work_start, m.work_end) == ("11:00", "20:00") and "weekend_hours" not in m.setup
    assert m.setup["schedule"]["5"] == [["09:00", "13:00"], ["14:00", "18:00"]]
    assert day_ranges(m, 6) == [(1320, 1680)] and day_ranges(m, 0) == []
    saturday = datetime(2026, 11, 21)
    assert on_shift(m, saturday.replace(hour=10)) and not on_shift(m, saturday.replace(hour=13, minute=30))
    assert on_shift(m, datetime(2026, 11, 23, 3, 0)) and not on_shift(m, datetime(2026, 11, 23, 4, 0))  # Sunday night into Monday
    assert not on_shift(m, datetime(2026, 11, 16, 12, 0))  # Monday off
    assert "Sat 09:00–13:00 and 14:00–18:00" in TeamDesk(athena)._hours_text(m)
    TeamDesk(athena)._save(m.id, work_days=[0, 1, 2, 3, 4])  # hours typed in the DM take over
    with athena.db.session() as s:
        assert "schedule" not in s.get(TeamMember, m.id).setup


def test_the_streak_counts_the_days_they_work(athena):
    sam = uid(athena, "sam")
    update_profile(athena.db, sam, by=sam, schedule=week(**{d: [r("11:00", "20:00")] for d in ("tue", "wed", "thu", "fri", "sat")}))
    w = goals.streak(athena, sam, at=datetime(2026, 11, 18, 12, 0))["week"]
    assert [x["workday"] for x in w] == [False, True, True, True, True, True, False]


async def test_the_chat_tool_takes_tuesday_to_saturday_with_saturday_from_home(athena):
    sam = uid(athena, "sam")
    asked: list[str | None] = []

    async def permission(tool, tool_input, summary=None):
        asked.append(summary)
        return "allow"

    async def call(args):
        asked.clear()
        return await athena.toolbox.call("set_my_hours", args, ToolContext(origin="web", operator=sam), permission=permission)

    out = await call({"days": ["tue", "wed", "thu", "fri", "sat"], "start": "11:00", "end": "20:00", "timezone": "Asia/Dhaka",
                      "per_day": [{"day": "saturday", "location": "home"}]})
    assert not out.is_error, out.content
    assert asked == ["Set your working hours to Tue–Fri 11:00–20:00 · Sat 11:00–20:00 from home (Asia/Dhaka), 45 h a week "
                     "(now Mon–Fri 09:00–17:30 (UTC), 42.5 h a week). Monday becomes a day off. Saturday becomes a working day. "
                     "Time zone UTC → Asia/Dhaka"]
    p = get_profile(athena.db, sam)
    assert p.working_days() == ["tue", "wed", "thu", "fri", "sat"] and p.location_on("sat") == "home" and p.weekly_hours() == 45
    assert "45 h a week" in out.content

    out = await call({"per_day": [{"day": "wed", "ranges": [r("09:00", "13:00"), r("14:00", "18:00")]}, {"day": "fri", "off": True}]})
    assert not out.is_error and "Wed 09:00–13:00 and 14:00–18:00" in asked[0] and "Friday becomes a day off" in asked[0]
    assert [h.end for h in get_profile(athena.db, sam).ranges_on("wed")] == ["13:00", "18:00"]

    out = await call({"enabled": False})
    assert not out.is_error and "Working hours turn off" in asked[0] and not get_profile(athena.db, sam).hours_enabled
    out = await call({"enabled": True})
    assert get_profile(athena.db, sam).working_days() == ["tue", "wed", "thu", "sat"]  # the days came back

    for args, words in (({"days": ["someday"]}, "'someday' isn't a day of the week"),
                        ({"per_day": [{"day": "tue", "ranges": [r("09:00", "12:00"), r("11:00", "14:00")]}]}, "overlap"),
                        ({"days": []}, "Keep at least one working day"), ({"start": "9am"}, "'9am' is not a time like 09:00"),
                        ({"timezone": "Asia/Dhaka"}, "Nothing to change"), ({}, "Say what to change")):
        out = await call(args)
        assert out.is_error and words in out.content and asked == [], args

    out = await athena.toolbox.call("show_my_profile", {}, ToolContext(origin="web", operator=sam))
    assert "Saturday" in out.content and "from home" in out.content


# ----- the editor: /account/hours and /welcome/hours -----------------------------------------------------------------------


def form(t: str, **days: list[tuple[str, str]] | tuple[list[tuple[str, str]], str]) -> dict[str, object]:
    """The editor's post: day=…, mon.start/mon.end per range, mon.location (and location_other)."""
    data: dict[str, object] = {"token": t, "schedule_form": "1", "hours_enabled": "on", "timezone": "Asia/Dhaka",
                               "briefing_lead": "15", "day": list(days)}
    for d, spec in days.items():
        ranges, place = spec if isinstance(spec, tuple) else (spec, "")
        data[f"{d}.start"] = [a for a, _ in ranges]
        data[f"{d}.end"] = [b for _, b in ranges]
        data[f"{d}.location"] = place if place in ("", "office", "home") else "other"
        data[f"{d}.location_other"] = "" if place in ("", "office", "home") else place
    return data


def test_the_editor_renders_seven_day_pills_and_a_row_per_day(sam):
    html = sam.get("/account/hours").text
    assert "Enable working hours" in html and 'name="schedule_form"' in html and "/static/hours.js" in html
    assert len(re.findall(r'<input type="checkbox" name="day" value="(\w+)"', html)) == 7
    assert 'value="mon" checked' in html and 'value="sat" aria-label' in html  # Mon–Fri on, the weekend off
    assert len(re.findall(r'class="hr-row on"', html)) == 5 and 'data-day="sun"' in html
    for piece in ('name="tue.start" value="09:00"', 'name="tue.location"', "Copy to all days", 'aria-label="Add a time range on Tuesday"',
                  "42.5 h a week · Mon–Fri", "Your week", 'name="briefing_lead"'):
        assert piece in html, piece


def test_the_form_saves_and_re_renders(sam, athena):
    t = token(sam.get("/account/hours").text)
    r = sam.post("/account/hours", data=form(t, tue=([("11:00", "20:00")], "office"), wed=[("09:00", "13:00"), ("14:00", "18:00")],
                                             sat=([("11:00", "20:00")], "home"), sun=([("22:00", "02:00")], "Dhaka hub")),
                 follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/account/hours?done=hours"
    p = get_profile(athena.db, uid(athena, "sam"))
    assert p.working_days() == ["tue", "wed", "sat", "sun"] and p.weekly_hours() == 9 + 8 + 9 + 4
    assert (p.location_on("tue"), p.location_on("sat"), p.location_on("sun"), p.location_on("wed")) == ("office", "home", "Dhaka hub", "")
    assert p.timezone == "Asia/Dhaka" and p.briefing_at == "10:45"  # 15 minutes before the usual 11:00 start
    html = sam.get("/account/hours?done=hours").text
    assert 'value="tue" checked' in html and 'value="mon" aria-label' in html and "30 h a week · Tue, Wed, Sat, Sun" in html
    wed = html[html.index('data-day="wed"'):html.index('data-day="thu"')]
    assert wed.count('name="wed.start"') == 2 and 'value="14:00"' in wed
    sun = html[html.index('data-day="sun" data-name'):]
    assert '<option value="other" selected>' in sun and 'value="Dhaka hub"' in sun
    assert "Saved. Your shift" in html


def test_refusals_come_back_in_words_with_what_was_typed(sam, athena):
    t = token(sam.get("/account/hours").text)
    r = sam.post("/account/hours", data=form(t, thu=[("09:00", "13:00"), ("12:00", "17:00")]))
    assert r.status_code == 422 and "Thursday&#39;s 09:00–13:00 and 12:00–17:00 overlap" in r.text
    assert 'value="thu" checked' in r.text and 'value="mon" aria-label' in r.text and 'value="12:00"' in r.text
    r = sam.post("/account/hours", data=form(t))
    assert r.status_code == 422 and "Pick at least one day you work, or turn working hours off." in r.text
    r = sam.post("/account/hours", data={**form(t, mon=[("09:00", "")])}, headers={"Accept": "application/json"})
    assert r.status_code == 422 and r.json()["error"] == "Monday needs a start and an end for each time range."
    assert get_profile(athena.db, uid(athena, "sam")).working_days() == ["mon", "tue", "wed", "thu", "fri"]  # nothing saved


def test_hours_off_keeps_the_days(sam, athena):
    t = token(sam.get("/account/hours").text)
    data = form(t, fri=[("10:00", "16:00")])
    data.pop("hours_enabled")
    assert sam.post("/account/hours", data=data, follow_redirects=False).status_code == 303
    p = get_profile(athena.db, uid(athena, "sam"))
    assert not p.hours_enabled and list(p.schedule) == ["fri"] and p.summary() == "Working hours off"
    assert "hr-card is-off" in sam.get("/account/hours").text


def test_the_first_day_step_is_the_same_editor(sam, athena):
    html = sam.get("/welcome/hours").text
    assert "Enable working hours" in html and "/static/hours.css" in html and "data-tz-detect" in html
    r = sam.post("/welcome/hours", data=form(token(html), mon=[("08:00", "12:00"), ("13:00", "17:00")], sat=([("10:00", "14:00")], "home")),
                 follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/morning?done=welcome"  # hours is the last step without a Slack bot
    p = get_profile(athena.db, uid(athena, "sam"))
    assert p.working_days() == ["mon", "sat"] and p.onboarding_done("hours") and p.weekly_hours() == 12
    r = sam.post("/welcome/hours", data=form(token(html), mon=[("08:00", "08:00")]))
    assert r.status_code == 422 and "Monday: a time range can&#39;t start and end at the same time (08:00)." in r.text


def test_the_api_takes_a_schedule(sam, athena):
    res = sam.put("/api/me/profile", json={"schedule": {"tue": {"ranges": [r("11:00", "20:00")], "location": "office"}}, "hours_enabled": True})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["schedule"] == {"tue": {"ranges": [r("11:00", "20:00")], "location": "office"}} and body["weekly_hours"] == 9
    assert body["days"] == ["tue"]  # the old field, kept readable
    res = sam.put("/api/me/profile", json={"schedule": {"tue": [r("11:00", "20:00"), r("19:00", "21:00")]}})
    assert res.status_code == 422 and "overlap" in res.json()["detail"]


def test_an_admin_reads_each_persons_hours_on_their_people_page(athena):
    sam = uid(athena, "sam")
    update_profile(athena.db, sam, by=sam, timezone="Asia/Dhaka", schedule=week(
        tue={"ranges": [r("11:00", "20:00")], "location": "office"}, sat={"ranges": [r("09:00", "13:00"), r("14:00", "18:00")], "location": "home"}))
    c = TestClient(create_app(athena, run_loop=False))
    c.__enter__()
    assert c.post("/api/auth/login", json={"email": "ada@example.com", "password": PW}).status_code == 200
    html = c.get(f"/settings/users/{sam}").text
    start = html.index('id="pp-hours-h"')
    part = html[start:html.index("</section>", start)]  # the hours card only (the role editor's cards follow it)
    assert "Working hours" in html and "17 h a week · Tue, Sat" in part
    assert "Tuesday" in part and "11:00–20:00" in part and "Office" in part and "09:00–13:00 and 14:00–18:00" in part and "Home" in part
    assert "Off: Monday, Wednesday, Thursday, Friday, Sunday" in part and "Time zone Asia/Dhaka" in part
    assert "<input" not in part and "<select" not in part  # to read, not to change
    c.__exit__(None, None, None)


def test_the_dm_handoff_comes_after_a_night_shift(athena):
    m = TeamMember(timezone="UTC", work_days=[4], work_start="22:00", work_end="06:00", setup={"schedule": {"4": [["22:00", "06:00"]]}})
    assert day_ranges(m, 4) == [(1320, 1800)]
    friday_night, saturday_morning = datetime(2026, 11, 20, 23, 0), datetime(2026, 11, 21, 5, 0)
    assert on_shift(m, friday_night) and on_shift(m, saturday_morning) and not on_shift(m, saturday_morning + timedelta(hours=1))
