"""Connect your calendar (calendar.py, /account/calendar): reading private iCal addresses, reminders, meeting time kept
free of nudges, and upcoming() for the morning page. Nothing here touches the network: fetches are stubbed."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient
from sqlalchemy import select

from athena import calendar as cal
from athena.connectors.chat_bot import ChatBot
from athena.db import TeamMember, now
from athena.db_everyday import CalendarEvent, CalendarSource
from athena.identity import CLI
from athena.profile import get_profile, update_profile
from athena.runtime import Athena
from athena.web.app import create_app

from conftest import FakeClient, make_config

FAST = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
GOOD = "correct horse battery staple"
GOOGLE = "https://calendar.google.com/calendar/ical/sam%40example.com/private-0123456789abcdef/basic.ics"


def ics(*events: str) -> str:
    return "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//Google Inc//Google Calendar 70.9054//EN\r\n" + "".join(events) + "END:VCALENDAR\r\n"


def vevent(uid: str, start: datetime, minutes: int = 30, summary: str = "Team standup", extra: str = "") -> str:
    end = start + timedelta(minutes=minutes)
    return (f"BEGIN:VEVENT\r\nUID:{uid}\r\nDTSTART:{start:%Y%m%dT%H%M%S}Z\r\nDTEND:{end:%Y%m%dT%H%M%S}Z\r\n"
            f"SUMMARY:{summary}\r\n{extra}END:VEVENT\r\n")


def soon(minutes: int) -> datetime:
    return (now() + timedelta(minutes=minutes)).replace(second=0, microsecond=0)


@pytest.fixture
def athena(tmp_path, monkeypatch) -> Athena:
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    a = Athena(make_config(tmp_path, features={"accounts": True}), client=FakeClient([]))
    a.accounts.hasher = FAST  # type: ignore[union-attr]
    return a


@pytest.fixture
def sam(athena):
    user, temp = athena.accounts.create(email="sam@example.com", role="engineer", name="Sam Rivera", by=CLI)
    athena.accounts.change_password(user.id, temp, GOOD)
    return user


@pytest.fixture
def feed(monkeypatch):
    """What the stubbed calendar address answers: set feed["text"] (or feed["error"])."""
    state: dict[str, Any] = {"text": ics(), "calls": 0}

    async def fake_fetch(url: str, **_: Any) -> str:
        state["calls"] += 1
        state["url"] = url
        if state.get("error"):
            raise cal.CalendarError(state["error"])
        return state["text"]

    monkeypatch.setattr(cal, "fetch_ics", fake_fetch)
    return state


@pytest.fixture
def client(athena, sam):
    with TestClient(create_app(athena, run_loop=False)) as c:
        r = c.post("/login", data={"email": "sam@example.com", "password": GOOD}, follow_redirects=False)
        assert r.status_code == 303
        yield c


def token(client: TestClient, path: str = "/account/calendar") -> str:
    html = client.get(path).text
    return html.split('name="token" value="', 1)[1].split('"', 1)[0]


# ----- parsing ------------------------------------------------------------------------------------------------------


def test_parse_reads_single_timed_events_and_leaves_out_the_rest():
    at = datetime(2026, 11, 17, 8, 0, tzinfo=UTC)
    text = ics(
        vevent("a", datetime(2026, 11, 17, 10, 0), summary="Team standup",
               extra="LOCATION:https://meet.google.com/abc-defg-hij\r\n"),
        # TZID in Berlin: 11:00 local is 10:00 UTC in November; a folded description with an escaped comma and a Zoom link
        "BEGIN:VEVENT\r\nUID:b\r\nDTSTART;TZID=Europe/Berlin:20261117T113000\r\nDTEND;TZID=Europe/Berlin:20261117T120000\r\n"
        "SUMMARY:Customer call\\, Jordan\r\nDESCRIPTION:Booked with tidycal.com.\\nJoin: https://us02web.zoom.us/j/123\r\n 4567?pwd=x\r\n"
        "BEGIN:VALARM\r\nACTION:DISPLAY\r\nDESCRIPTION:Not the event's\r\nTRIGGER:-PT10M\r\nEND:VALARM\r\nEND:VEVENT\r\n",
        # floating time: the person's own zone; DURATION instead of DTEND; marked free
        "BEGIN:VEVENT\r\nUID:c\r\nDTSTART:20261117T140000\r\nDURATION:PT1H30M\r\nSUMMARY:Lunch\r\nTRANSP:TRANSPARENT\r\nEND:VEVENT\r\n",
        "BEGIN:VEVENT\r\nUID:d\r\nDTSTART;VALUE=DATE:20261117\r\nSUMMARY:Holiday\r\nEND:VEVENT\r\n",  # all day: left out
        vevent("e", datetime(2026, 11, 18, 9, 0), summary="Weekly sync", extra="RRULE:FREQ=WEEKLY\r\n"),  # repeating: counted
        vevent("f", datetime(2026, 11, 18, 9, 0), summary="Moved standup", extra="RECURRENCE-ID:20261118T090000Z\r\n"),
        vevent("g", datetime(2026, 11, 18, 12, 0), summary="Cancelled", extra="STATUS:CANCELLED\r\n"),
        vevent("h", datetime(2026, 11, 30, 9, 0), summary="Too far"),
        vevent("i", datetime(2026, 11, 16, 9, 0), summary="Already over"),
    )
    parsed = cal.parse_ics(text, zone="Asia/Dhaka", at=at)
    assert [e.uid for e in parsed.events] == ["c", "a", "b"], "earliest first: 14:00 in Dhaka is 08:00 UTC"
    c, a, b = parsed.events
    assert a.start == datetime(2026, 11, 17, 10, 0, tzinfo=UTC) and a.end - a.start == timedelta(minutes=30)
    assert (a.via, a.join_url) == ("Google Meet", "https://meet.google.com/abc-defg-hij")
    assert b.start == datetime(2026, 11, 17, 10, 30, tzinfo=UTC) and b.title == "Customer call, Jordan"
    assert (b.via, b.join_url, b.booked_via) == ("Zoom", "https://us02web.zoom.us/j/1234567?pwd=x", "TidyCal")
    assert c.start == datetime(2026, 11, 17, 8, 0, tzinfo=UTC) and c.end - c.start == timedelta(minutes=90) and not c.busy
    assert parsed.skipped_recurring == 2


def test_addresses_are_https_encrypted_and_never_shown(athena, sam):
    with pytest.raises(cal.CalendarError):
        cal.add_source(athena, sam.id, "http://example.com/cal.ics", by=sam.id)
    with pytest.raises(cal.CalendarError):
        cal.add_source(athena, sam.id, "not a url", by=sam.id)
    src = cal.add_source(athena, sam.id, GOOGLE.replace("https://", "webcal://"), by=sam.id)
    assert src.kind == "google" and src.label == "Google Calendar"
    assert "private-" not in src.url_secret and athena.secret_box.decrypt(src.url_secret) == GOOGLE
    assert src.url_hint == "calendar.google.com · ••••asic" and "0123456789" not in src.url_hint
    with pytest.raises(cal.CalendarError, match="already"):
        cal.add_source(athena, sam.id, GOOGLE, by=sam.id)
    other = cal.add_source(athena, sam.id, "https://cal.example.org/team.ics", by=sam.id, label="Team rota")
    assert other.kind == "ics" and other.label == "Team rota"


def test_refresh_stores_events_keeps_reminders_and_reports_failures(athena, sam, feed):
    src = cal.add_source(athena, sam.id, GOOGLE, by=sam.id)
    start = soon(120)
    feed["text"] = ics(vevent("m1", start, extra="URL:https://meet.google.com/xyz-abcd-efg\r\n"), vevent("m2", soon(300), summary="1:1"))
    got = asyncio.run(cal.refresh(athena, src.id))
    assert got.ok and got.events == 2 and feed["url"] == GOOGLE
    with athena.db.session() as s:
        rows = list(s.scalars(select(CalendarEvent).order_by(CalendarEvent.start_at)))
        s.get(CalendarEvent, rows[0].id).reminded_at = now()
    assert [r.title for r in rows] == ["Team standup", "1:1"] and rows[0].join_url.startswith("https://meet.google.com/")
    asyncio.run(cal.refresh(athena, src.id))
    with athena.db.session() as s:
        again = list(s.scalars(select(CalendarEvent).order_by(CalendarEvent.start_at)))
        stored = s.get(CalendarSource, src.id)
    assert again[0].reminded_at is not None and again[1].reminded_at is None, "a reminder already sent stays sent"
    assert stored.event_count == 2 and stored.last_error == "" and stored.last_ok_at is not None

    feed["error"] = "the calendar answered 404: the address may have been reset. Copy it again."
    got = asyncio.run(cal.refresh(athena, src.id))
    with athena.db.session() as s:
        stored = s.get(CalendarSource, src.id)
        kept = len(list(s.scalars(select(CalendarEvent))))
    assert not got.ok and "404" in stored.last_error and kept == 2, "a failed read keeps what was read before"


def test_busy_only_keeps_no_titles_or_links(athena, sam, feed):
    update_profile(athena.db, sam.id, by=sam.id, calendar={"busy_only": True})
    src = cal.add_source(athena, sam.id, GOOGLE, by=sam.id)
    feed["text"] = ics(vevent("m1", soon(60), summary="Salary review", extra="LOCATION:https://meet.google.com/abc-defg-hij\r\n"))
    asyncio.run(cal.refresh(athena, src.id))
    [meeting] = cal.upcoming(athena, sam.id)
    assert meeting["title"] == "Busy" and meeting["href"] is None


def test_upcoming_is_the_morning_contract(athena, sam, feed):
    src = cal.add_source(athena, sam.id, GOOGLE, by=sam.id)
    first, booked = soon(90), soon(200)
    feed["text"] = ics(vevent("a", first, extra="URL:https://meet.google.com/abc-defg-hij\r\n"),
                       vevent("b", booked, summary="Customer call", extra="DESCRIPTION:Scheduled with TidyCal (tidycal.com)\r\n"),
                       vevent("c", soon(60 * 30), summary="Tomorrow evening"))
    asyncio.run(cal.refresh(athena, src.id))
    meetings = cal.upcoming(athena, sam.id, hours=24)
    assert [m["title"] for m in meetings] == ["Team standup", "Customer call"]
    m = meetings[0]
    assert set(m) >= {"title", "start", "end", "source", "remind_at", "href"}
    assert m["start"] == first.isoformat() + "Z" and m["remind_at"] == (first - timedelta(minutes=10)).isoformat() + "Z"
    assert m["source"] == "Google Calendar" and m["href"] == "https://meet.google.com/abc-defg-hij"
    assert meetings[1]["source"] == "TidyCal" and meetings[1]["href"] is None
    cal.save_prefs(athena, sam.id, by=sam.id, remind_minutes=0)
    assert cal.upcoming(athena, sam.id)[0]["remind_at"] is None
    assert len(cal.upcoming(athena, sam.id, hours=48)) == 3


def test_busy_blocks_only_when_asked(athena, sam, feed):
    src = cal.add_source(athena, sam.id, GOOGLE, by=sam.id)
    start = now() - timedelta(minutes=5)
    feed["text"] = ics(vevent("now", start, minutes=30), vevent("free", start, minutes=30, summary="Focus", extra="TRANSP:TRANSPARENT\r\n"))
    asyncio.run(cal.refresh(athena, src.id))
    assert cal.busy(athena, sam.id) is True
    assert cal.busy(athena, sam.id, now() + timedelta(hours=1)) is False
    cal.save_prefs(athena, sam.id, by=sam.id, block_meetings=False)
    assert cal.busy(athena, sam.id) is False
    assert cal.busy(athena, None) is False


class StubBot(ChatBot):
    surface = "slack"
    label = "Slack"

    def __init__(self) -> None:  # no connector settings needed
        self.posts: list[tuple[str, str]] = []

    async def post(self, channel: str, text: str, **_: Any) -> Any:
        self.posts.append((channel, text))


def _link_dm(athena, user_id: str, monkeypatch) -> StubBot:
    bot = StubBot()
    with athena.db.session() as s:
        s.add(TeamMember(principal_id=user_id, surface="slack", connector="chat", chat_user_id="U1", dm_channel="D1", opted_in_at=now()))
    real = athena.connectors.get
    monkeypatch.setattr(athena.connectors, "get", lambda name: bot if name == "chat" else real(name))
    return bot


def test_reminders_go_to_the_dm_once_and_at_the_right_time(athena, sam, feed, monkeypatch):
    bot = _link_dm(athena, sam.id, monkeypatch)
    update_profile(athena.db, sam.id, by=sam.id, timezone="UTC")
    src = cal.add_source(athena, sam.id, GOOGLE, by=sam.id)
    start = soon(8)
    feed["text"] = ics(vevent("soon", start, summary="Customer call", extra="LOCATION:https://meet.google.com/abc-defg-hij\r\n"),
                       vevent("later", soon(14), summary="Later"))
    asyncio.run(cal.refresh(athena, src.id))
    assert asyncio.run(cal.send_reminders(athena)) == 1
    [(channel, text)] = bot.posts
    assert channel == "D1" and text.startswith("Customer call in ") and "https://meet.google.com/abc-defg-hij" in text
    assert f"{start:%H:%M}" in text
    assert asyncio.run(cal.send_reminders(athena)) == 0, "each meeting is reminded once"
    assert asyncio.run(cal.send_reminders(athena, now() + timedelta(minutes=5))) == 1  # "Later" is now 10 minutes away
    cal.save_prefs(athena, sam.id, by=sam.id, remind_minutes=0)
    feed["text"] = ics(vevent("x", soon(6), summary="No reminder"))
    asyncio.run(cal.refresh(athena, src.id))
    assert asyncio.run(cal.send_reminders(athena)) == 0


def test_tick_reads_due_calendars_and_does_nothing_without_any(athena, sam, feed):
    assert asyncio.run(cal.tick(athena)) is None
    src = cal.add_source(athena, sam.id, GOOGLE, by=sam.id)
    feed["text"] = ics(vevent("a", soon(120)))
    stats = asyncio.run(cal.tick(athena, wait=True))
    assert stats == {"calendars_read": 1, "reminders": 0} and feed["calls"] == 1
    assert asyncio.run(cal.tick(athena)) is None, "read again only after 15 minutes"
    with athena.db.session() as s:
        s.get(CalendarSource, src.id).last_fetch_at = now() - timedelta(minutes=16)

    async def in_the_loop() -> dict[str, int] | None:
        stats = await cal.tick(athena)  # the proactive loop: reading starts in the background
        assert await cal.tick(athena) is None or src.id not in cal._reading, "never read twice at once"
        await asyncio.gather(*list(cal._tasks))
        return stats

    assert asyncio.run(in_the_loop()) == {"calendars_reading": 1, "reminders": 0}
    assert feed["calls"] == 2 and not cal._reading
    stats = asyncio.run(athena.tick())
    assert "calendar" not in stats, "nothing due: the loop doesn't mention calendars"


def test_nudges_wait_while_the_person_is_in_a_meeting(athena, sam, feed, monkeypatch):
    _link_dm(athena, sam.id, monkeypatch)
    src = cal.add_source(athena, sam.id, GOOGLE, by=sam.id)
    feed["text"] = ics(vevent("now", now() - timedelta(minutes=5), minutes=30))
    asyncio.run(cal.refresh(athena, src.id))
    with athena.db.session() as s:
        member = s.scalars(select(TeamMember)).first()
    assert athena.team._in_meeting(member, now()) is True
    assert athena.team._in_meeting(member, now() + timedelta(hours=2)) is False


# ----- fetching (no network: httpx's mock transport, and the host guard stubbed) -------------------------------------


def test_fetch_follows_https_redirects_and_refuses_the_rest(monkeypatch):
    import athena.crawl

    async def public(host: str, allow_private: bool = False) -> None:
        if host == "10.0.0.1":
            raise PermissionError("private")

    monkeypatch.setattr(athena.crawl, "public_host_guard", public)
    body = ics(vevent("a", datetime(2030, 1, 1, 9, 0)))

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/moved.ics":
            return httpx.Response(302, headers={"location": "https://cal.example.org/real.ics"})
        if path == "/insecure.ics":
            return httpx.Response(302, headers={"location": "http://cal.example.org/real.ics"})
        if path == "/gone.ics":
            return httpx.Response(404)
        if path == "/page.ics":
            return httpx.Response(200, text="<html>Sign in</html>")
        if path == "/huge.ics":
            return httpx.Response(200, content=b"BEGIN:VCALENDAR\r\n" + b"X" * (cal.MAX_BYTES + 10))
        return httpx.Response(200, text=body)

    t = httpx.MockTransport(handler)
    assert "UID:a" in asyncio.run(cal.fetch_ics("https://cal.example.org/moved.ics", transport=t))
    for path, words in (("insecure", "isn't https"), ("gone", "404"), ("page", "didn't return a calendar"), ("huge", "larger than")):
        with pytest.raises(cal.CalendarError, match=words):
            asyncio.run(cal.fetch_ics(f"https://cal.example.org/{path}.ics", transport=t))
    with pytest.raises(cal.CalendarError, match="can't reach"):
        asyncio.run(cal.fetch_ics("https://10.0.0.1/x.ics", transport=t))


# ----- the page and its API ----------------------------------------------------------------------------------------------


def test_calendar_page_connects_reads_and_disconnects(client, athena, sam, feed):
    page = client.get("/account/calendar")
    assert page.status_code == 200
    html = page.text
    assert "Connect your calendar" in html and "Secret address in iCal format" in html and "Not connected" in html
    assert "TidyCal" in html and "Needs Google Calendar" in html and "There's no TidyCal token to paste" in html
    assert "Sign in with Google" not in html, "no OAuth app: the private iCal address instead"

    t = token(client)
    bad = client.post("/account/calendar/sources", data={"token": t, "url": "ftp://nope"}, follow_redirects=False)
    assert bad.status_code == 303 and "error=" in bad.headers["location"]

    start = soon(180)
    feed["text"] = ics(vevent("a", start, summary="Klasio product sync", extra="LOCATION:https://zoom.us/j/9876543210\r\n"))
    r = client.post("/account/calendar/sources", data={"token": t, "url": GOOGLE}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/account/calendar?done=connected"
    html = client.get("/account/calendar?done=connected").text
    assert "Connected" in html and "calendar.google.com · ••••asic" in html and GOOGLE not in html
    assert "Zoom" in html and "1 meeting in the next 7 days" in html and "Through Google Calendar" in html
    assert "Klasio product sync in " in html, "the reminder preview is the real next meeting"
    assert client.get("/api/me/meetings").json()[0]["title"] == "Klasio product sync"

    [src] = cal.sources(athena, sam.id)
    feed["error"] = "the calendar answered 404: the address may have been reset. Copy it again."
    r = client.post(f"/account/calendar/sources/{src.id}/refresh", data={"token": t}, follow_redirects=False)
    assert "error=" in r.headers["location"]
    assert "the address may have been reset" in client.get("/account/calendar").text
    feed.pop("error")

    r = client.post(f"/account/calendar/sources/{src.id}/delete", data={"token": t}, follow_redirects=False)
    assert r.headers["location"] == "/account/calendar?done=removed"
    assert cal.sources(athena, sam.id) == [] and client.get("/api/me/meetings").json() == []
    assert client.post("/account/calendar/sources/cal_nope/delete", data={"token": t}).status_code == 404


def test_first_read_failure_keeps_the_calendar_and_says_why(client, athena, sam, feed):
    feed["error"] = "couldn't reach the calendar (ConnectTimeout); Athena tries again in 15 minutes"
    r = client.post("/account/calendar/sources", data={"token": token(client), "url": GOOGLE}, follow_redirects=False)
    assert "first+read+failed" in r.headers["location"] or "first%20read%20failed" in r.headers["location"]
    assert len(cal.sources(athena, sam.id)) == 1


def test_calendar_settings_save_and_autosave_json(client, athena, sam, feed):
    t = token(client)
    r = client.post("/account/calendar/settings", data={"token": t, "remind_minutes": "15", "block_meetings": "on"}, follow_redirects=False)
    assert r.status_code == 303
    prefs = cal.prefs(get_profile(athena.db, sam.id))
    assert prefs == {"remind_minutes": 15, "block_meetings": True, "busy_only": False}
    r = client.post("/account/calendar/settings", data={"token": t, "remind_minutes": "7"}, headers={"Accept": "application/json"})
    assert r.status_code == 422 and "5, 10 or 15" in r.json()["error"]
    src = cal.add_source(athena, sam.id, GOOGLE, by=sam.id)
    feed["text"] = ics(vevent("a", soon(60), summary="Private thing"))
    asyncio.run(cal.refresh(athena, src.id))
    r = client.post("/account/calendar/settings", data={"token": t, "remind_minutes": "10", "busy_only": "on"},
                    headers={"Accept": "application/json"})
    assert r.json()["ok"] is True
    assert cal.upcoming(athena, sam.id)[0]["title"] == "Busy", "turning busy-only on drops the details right away"
    assert client.post("/account/calendar/settings", data={"token": "wrong"}).status_code == 403


def test_the_calendar_needs_a_signed_in_person(athena, sam):
    with TestClient(create_app(athena, run_loop=False)) as c:
        assert c.get("/api/me/meetings").status_code == 401
        assert c.get("/account/calendar").status_code == 401
