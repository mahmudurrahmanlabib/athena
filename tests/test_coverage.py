"""Alone mode (sprint task E, issue #98): per product, Athena knows when nobody who covers it is on shift.

The week used throughout: Monday 7 to Sunday 13 December 2026, no daylight-saving change, athena.yaml in UTC.
- FlyWP: Imon in Dhaka (UTC+6), Sun-Thu 10:00-19:00 local = 04:00-13:00 UTC; Ana in Berlin (UTC+1), Mon-Fri
  09:00-17:00 local = 08:00-16:00 UTC. Covered 9 h on Sunday, 12 h Monday to Thursday, 8 h on Friday: 65 of 168 hours.
- Klasio: Sam in New York (UTC-5), Mon-Fri 09:00-17:00 local = 14:00-22:00 UTC: 40 of 168 hours.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from argon2 import PasswordHasher
from sqlalchemy import select

from athena import coverage
from athena.access import set_user_projects
from athena.commands import run_command
from athena.connectors.chat_bot import SLASH_COMMANDS, Collector
from athena.db import AuditEvent
from athena.identity import CLI
from athena.overview import overview
from athena.product_readiness import check_product
from athena.profile import update_profile
from athena.runtime import Athena
from athena.web.ui import alone_line

from conftest import FakeClient, make_config

FAST = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
MON = datetime(2026, 12, 7)  # Monday 00:00 UTC


def days(names: str, start: str, end: str) -> dict[str, Any]:
    return {d: {"ranges": [{"start": start, "end": end}]} for d in names.split()}


PEOPLE = {  # name -> (time zone, schedule, product slug)
    "imon": ("Asia/Dhaka", days("sun mon tue wed thu", "10:00", "19:00"), "flywp"),
    "ana": ("Europe/Berlin", days("mon tue wed thu fri", "09:00", "17:00"), "flywp"),
    "sam": ("America/New_York", days("mon tue wed thu fri", "09:00", "17:00"), "klasio"),
}


def build(tmp_path, monkeypatch, *, on: bool = True, products=("FlyWP", "Klasio"), **extra: Any) -> tuple[Athena, dict[str, str]]:
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    features = {"accounts": True, **({"off_hours": True} if on else {}), **extra.pop("features", {})}
    athena = Athena(make_config(tmp_path, products=list(products), features=features, **extra), client=FakeClient([]))
    athena.accounts.hasher = FAST  # type: ignore[union-attr]
    ids = {}
    for name, (zone, schedule, slug) in PEOPLE.items():
        user, _ = athena.accounts.create(email=f"{name}@example.com", role="engineer", name=name.title(), by=CLI)
        update_profile(athena.db, user.id, by="test", schedule=schedule, hours_enabled=True, timezone=zone)
        product = athena.products.resolve(slug)
        if product is not None:
            set_user_projects(athena.db, user.id, [product.id], by="test", org_id=athena.config.organization_id)
        ids[name] = user.id
    return athena, ids


def alone_hours(athena: Athena, product: str | None) -> int:
    return sum(coverage.alone(athena, product, MON + timedelta(hours=h, minutes=30)) for h in range(168))


# ----- the week -------------------------------------------------------------------------------------------------------


def test_a_week_of_shifts_in_three_time_zones_leaves_each_product_alone_for_its_own_hours(tmp_path, monkeypatch):
    athena, _ = build(tmp_path, monkeypatch)
    assert alone_hours(athena, "flywp") == 168 - 65
    assert alone_hours(athena, "klasio") == 168 - 40
    flywp = athena.products.resolve("flywp")
    assert alone_hours(athena, flywp.id) == 103  # an id, a slug or the Product itself
    hourly = {h: coverage.alone(athena, flywp, MON + timedelta(hours=h, minutes=30)) for h in range(24)}
    assert [h for h, alone in hourly.items() if not alone] == list(range(4, 16))  # Monday: Imon 04-13, Ana 08-16 UTC
    saturday = MON + timedelta(days=5)
    assert all(coverage.alone(athena, "flywp", saturday + timedelta(hours=h)) for h in range(24))
    sunday = MON + timedelta(days=6)
    assert [h for h in range(24) if not coverage.alone(athena, "flywp", sunday + timedelta(hours=h, minutes=30))] == list(range(4, 13))


def test_a_shift_starts_and_ends_on_the_persons_own_wall_clock(tmp_path, monkeypatch):
    athena, _ = build(tmp_path, monkeypatch)
    tue = MON + timedelta(days=1)
    assert coverage.alone(athena, "flywp", tue + timedelta(hours=3, minutes=59))  # 09:59 in Dhaka
    assert not coverage.alone(athena, "flywp", tue + timedelta(hours=4))  # 10:00 in Dhaka
    assert not coverage.alone(athena, "klasio", tue + timedelta(hours=21, minutes=59))  # 16:59 in New York
    assert coverage.alone(athena, "klasio", tue + timedelta(hours=22))  # 17:00 in New York
    summer = datetime(2026, 7, 7, 13, 30)  # a Tuesday: New York is UTC-4, so 09:30 local is 13:30 UTC
    assert not coverage.alone(athena, "klasio", summer)
    assert coverage.alone(athena, "klasio", summer + timedelta(hours=8))  # 17:30 local


def test_the_status_says_since_when_and_who_is_next(tmp_path, monkeypatch):
    athena, ids = build(tmp_path, monkeypatch)
    st = coverage.status(athena, "flywp", MON + timedelta(hours=18))
    assert st["alone"] and st["nobody_on_shift"] and st["enabled"]
    assert st["since"] == MON + timedelta(hours=16) and st["next_shift_at"] == MON + timedelta(days=1, hours=4)
    assert st["next_person"] == {"id": ids["imon"], "name": "Imon"} and st["on_shift"] == []
    assert st["label"] == "Alone for FlyWP since 16:00 — next shift 04:00 (Imon)"
    dhaka = coverage.status(athena, "flywp", MON + timedelta(hours=18), zone="Asia/Dhaka")
    assert dhaka["label"] == "Alone for FlyWP since 22:00 — next shift 10:00 (Imon)"

    st = coverage.status(athena, "flywp", MON + timedelta(hours=10))
    assert not st["alone"] and st["next_shift_at"] is None
    assert st["since"] == MON + timedelta(hours=4) and st["until"] == MON + timedelta(hours=16)  # Imon then Ana, one stretch
    assert [p["name"] for p in st["on_shift"]] == ["Ana", "Imon"]
    assert st["label"] == "FlyWP: Ana and Imon on shift until 16:00"

    saturday_noon = MON + timedelta(days=5, hours=12)
    st = coverage.status(athena, "klasio", saturday_noon)
    assert st["label"] == "Alone for Klasio since 22:00 — next shift Mon 14:00 (Sam)"  # more than a day away: the weekday
    assert coverage.to_json(st)["next_shift_at"] == "2026-12-14T14:00:00Z"


def test_a_day_off_or_leave_is_a_day_left_out_of_the_hours(tmp_path, monkeypatch):
    athena, ids = build(tmp_path, monkeypatch)
    friday = MON + timedelta(days=4, hours=10)
    assert not coverage.alone(athena, "flywp", friday)  # Ana works Fridays
    update_profile(athena.db, ids["ana"], by="test", schedule=days("mon tue wed thu", "09:00", "17:00"))
    assert coverage.alone(athena, "flywp", friday)  # Ana is on leave on Friday; Imon never works Fridays
    assert alone_hours(athena, "flywp") == 103 + 8
    update_profile(athena.db, ids["imon"], by="test", hours_enabled=False)  # working hours off: never on shift
    assert coverage.alone(athena, "flywp", MON + timedelta(hours=5))
    assert not coverage.alone(athena, "flywp", MON + timedelta(hours=9))  # Ana still is


def test_an_overnight_shift_covers_past_midnight(tmp_path, monkeypatch):
    athena, ids = build(tmp_path, monkeypatch)
    night, _ = athena.accounts.create(email="nina@example.com", role="engineer", name="Nina", by=CLI)
    update_profile(athena.db, night.id, by="test", schedule=days("mon", "22:00", "06:00"), hours_enabled=True, timezone="UTC")
    athena.config.off_hours.cover = {"klasio": [night.id]}  # cover names who covers a product, over its assignments
    assert [p.id for p in coverage.covering(athena, "klasio")] == [night.id]
    assert not coverage.alone(athena, "klasio", MON + timedelta(days=1, hours=2))  # Tuesday 02:00, still Monday's shift
    assert coverage.alone(athena, "klasio", MON + timedelta(days=1, hours=6))
    assert coverage.alone(athena, "klasio", MON + timedelta(hours=15))  # Sam no longer counts for Klasio


def test_who_covers_a_product_assignments_its_lead_then_everyone(tmp_path, monkeypatch):
    athena, ids = build(tmp_path, monkeypatch, products=("FlyWP", "Klasio", "Dokan"))
    assert {p.id for p in coverage.covering(athena, "flywp")} == {ids["imon"], ids["ana"]}
    everyone = {p.id for p in coverage.covering(athena, None)}
    assert {ids["imon"], ids["ana"], ids["sam"], "lead"} <= everyone  # work with no product: everyone who works cases
    assert {p.id for p in coverage.covering(athena, "dokan")} == everyone  # nobody assigned: everyone
    assert {p.id for p in coverage.covering(athena, "no-such-product")} == everyone
    with athena.db.session() as s:
        from athena.db import Product

        s.get(Product, athena.products.resolve("dokan").id).settings = {"lead": ids["sam"]}
    assert [p.id for p in coverage.covering(athena, "dokan")] == [ids["sam"]]
    athena.accounts.update(ids["ana"], by=CLI, disabled=True)  # a disabled account covers nothing
    assert [p.id for p in coverage.covering(athena, "flywp")] == [ids["imon"]]


def test_with_alone_mode_off_nothing_is_ever_alone(tmp_path, monkeypatch):
    athena, _ = build(tmp_path, monkeypatch, on=False)
    saturday = MON + timedelta(days=5, hours=12)
    assert not coverage.alone(athena, "flywp", saturday) and not athena.alone.alone("flywp", saturday)
    st = coverage.status(athena, "flywp", saturday)
    assert st["enabled"] is False and st["alone"] is False and st["nobody_on_shift"] is True
    assert athena.pager.alone(None) is None  # pager.page_l5 "alone" pages nobody, as before
    assert not athena.alone.configured("flywp")
    athena.config.features["off_hours"] = True
    athena.config.off_hours.enabled = False  # the switch in the block turns it off without touching the flag
    assert not coverage.alone(athena, "flywp", saturday)


def test_the_pager_asks_alone_mode_whether_to_page(tmp_path, monkeypatch):
    athena, _ = build(tmp_path, monkeypatch)
    flywp = athena.products.resolve("flywp").id
    monkeypatch.setattr(coverage, "now", lambda: MON + timedelta(days=5, hours=12))
    assert athena.pager.alone(flywp) is True
    athena.config.pager.page_l5 = "alone"
    athena.config.features["pager"] = True
    assert athena.pager.should_page(flywp)
    monkeypatch.setattr(coverage, "now", lambda: MON + timedelta(hours=10))
    assert athena.pager.alone(flywp) is False and not athena.pager.should_page(flywp)


def test_the_off_hours_block_keeps_its_levels_apart():
    from pydantic import ValidationError

    from athena.config import OffHoursConfig

    cfg = OffHoursConfig()
    assert (cfg.enabled, cfg.auto_upto_level, cfg.stall_levels, cfg.page_level, cfg.holding_reply,
            cfg.one_holding_per_case) == (True, 2, [3, 4], 5, True, True)
    for bad in ({"stall_levels": [2, 3]}, {"stall_levels": [5]}, {"page_level": 2}, {"stall_levels": [7]}):
        with pytest.raises(ValidationError):
            OffHoursConfig(**bad)


# ----- coverage.changed ---------------------------------------------------------------------------------------------


def changes(athena: Athena) -> list[dict[str, Any]]:
    with athena.db.session() as s:
        return [e.detail for e in s.scalars(select(AuditEvent).where(AuditEvent.action == coverage.EVENT).order_by(AuditEvent.id))]


async def test_coverage_changed_fires_once_per_flip_and_not_on_the_first_look(tmp_path, monkeypatch):
    athena, ids = build(tmp_path, monkeypatch)
    heard: list[dict[str, Any]] = []

    async def listener(event: dict[str, Any]) -> None:
        heard.append(event)

    def broken(event: dict[str, Any]) -> None:
        raise RuntimeError("a listener bug")

    athena.alone.on_change += [broken, listener]
    first = await athena.alone.tick(MON + timedelta(hours=3))  # both alone: recorded, nothing fired
    assert first == {"products": 2, "alone": 2, "changed": 0} and changes(athena) == [] and heard == []
    assert await athena.alone.tick(MON + timedelta(hours=3, minutes=30)) == {"products": 2, "alone": 2, "changed": 0}
    out = await athena.alone.tick(MON + timedelta(hours=4))  # Imon starts: FlyWP is covered
    assert out == {"products": 2, "alone": 1, "changed": 1}
    [event] = changes(athena)
    flywp = athena.products.resolve("flywp")
    assert event["product_id"] == flywp.id and event["slug"] == "flywp" and event["alone"] is False and event["was_alone"] is True
    assert event["on_shift"] == [{"id": ids["imon"], "name": "Imon"}] and event["until"] == "2026-12-07T16:00:00Z"
    assert len(heard) == 1 and heard[0]["alone"] is False and heard[0]["at"] == "2026-12-07T04:00:00Z"
    assert heard[0]["label"] == "FlyWP: Imon on shift until 16:00"
    await athena.alone.tick(MON + timedelta(hours=5))
    assert len(changes(athena)) == 1  # still covered: no second event
    await athena.alone.tick(MON + timedelta(hours=16))  # Ana leaves FlyWP alone again; Sam started Klasio at 14:00
    by_slug = {e["slug"]: e for e in changes(athena)[1:]}
    assert by_slug["klasio"]["alone"] is False and by_slug["klasio"]["on_shift"][0]["name"] == "Sam"
    last = by_slug["flywp"]
    assert last["alone"] is True and last["next_shift_at"] == "2026-12-08T04:00:00Z" and last["next_person"]["name"] == "Imon"
    assert last["since"] == "2026-12-07T16:00:00Z" and len(changes(athena)) == 3 and len(heard) == 3

    again = Athena(athena.config, client=FakeClient([]))  # a restart remembers where each product stood
    assert (await again.alone.tick(MON + timedelta(hours=16, minutes=5)))["changed"] == 0
    assert len(changes(again)) == 3


async def test_the_tick_records_coverage_only_with_alone_mode_on(tmp_path, monkeypatch):
    off, _ = build(tmp_path / "off", monkeypatch, on=False)
    assert await off.alone.tick(MON) is None
    assert "coverage" not in await off.tick()
    on, _ = build(tmp_path / "on", monkeypatch)
    stats = await on.tick()
    assert stats["coverage"]["products"] == 2


async def test_with_no_products_one_line_covers_all_work(tmp_path, monkeypatch):
    athena, ids = build(tmp_path, monkeypatch, products=())
    assert (await athena.alone.tick(MON + timedelta(hours=3)))["products"] == 1
    st = coverage.status(athena, None, MON + timedelta(days=5, hours=12))
    assert st["product"] is None and st["label"].startswith("Alone since ")


# ----- where it shows -------------------------------------------------------------------------------------------------


def test_the_overview_shows_alone_mode_per_product_only_when_it_is_on(tmp_path, monkeypatch):
    off, _ = build(tmp_path / "off", monkeypatch, on=False)
    assert "coverage" not in overview(off, off.identity.get("lead"))
    athena, ids = build(tmp_path / "on", monkeypatch)
    lead = athena.identity.get("lead")
    o = overview(athena, lead, at=MON + timedelta(hours=18))
    labels = [r["label"] for r in o["coverage"]]
    assert labels[0] == "Alone for FlyWP since 16:00 — next shift 04:00 (Imon)"  # alone ones first
    assert labels[1] == "Klasio: Sam on shift until 22:00"
    assert o["coverage"][0]["next_shift_at"] == "2026-12-08T04:00:00Z"
    klasio = athena.products.resolve("klasio").id
    picked = overview(athena, lead, product_id=klasio, at=MON + timedelta(hours=18))
    assert [r["product_id"] for r in picked["coverage"]] == [klasio]
    update_profile(athena.db, "lead", by="test", timezone="Asia/Dhaka")  # labels in the reader's time zone
    o = overview(athena, athena.identity.get("lead"), at=MON + timedelta(hours=18))
    assert o["coverage"][0]["label"] == "Alone for FlyWP since 22:00 — next shift 10:00 (Imon)"


def test_the_console_header_shows_a_pill_while_a_product_is_alone(tmp_path, monkeypatch):
    athena, _ = build(tmp_path, monkeypatch)
    lead = athena.identity.get("lead")

    def request(project: str = "") -> Any:
        return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(athena=athena)), state=SimpleNamespace(),
                               cookies={"athena_project": project} if project else {})

    monkeypatch.setattr(coverage, "now", lambda: MON + timedelta(days=5, hours=12))  # Saturday: both alone
    line = alone_line(request(), lead)
    assert line is not None and line["label"] == "Alone for 2 products" and "Alone for FlyWP" in line["title"]
    monkeypatch.setattr(coverage, "now", lambda: MON + timedelta(hours=18))  # FlyWP alone, Klasio covered
    assert alone_line(request(), lead)["label"].startswith("Alone for FlyWP since")
    athena.config.features["off_hours"] = False
    assert alone_line(request(), lead) is None


async def test_slash_status_says_who_is_on_shift(tmp_path, monkeypatch):
    assert "status" in SLASH_COMMANDS
    athena, _ = build(tmp_path, monkeypatch)
    monkeypatch.setattr(coverage, "now", lambda: MON + timedelta(hours=18))
    out = Collector()
    await run_command(athena, "/status", out, via="slack", operator=athena.identity.get("lead"))
    text = "\n".join(out.parts)
    assert "Alone for FlyWP since 16:00 — next shift 04:00 (Imon)" in text and "Klasio: Sam on shift" in text
    athena.config.features["off_hours"] = False
    out = Collector()
    await run_command(athena, "/status", out, via="slack", operator=athena.identity.get("lead"))
    assert "Alone mode is off" in "\n".join(out.parts)


def test_readiness_says_alone_mode_is_set_when_someone_keeps_hours(tmp_path, monkeypatch):
    athena, ids = build(tmp_path, monkeypatch)
    checks = {c.name: c for c in check_product(athena, "flywp")}
    assert checks["alone mode set"].ok is True
    update_profile(athena.db, ids["imon"], by="test", hours_enabled=False)
    update_profile(athena.db, ids["ana"], by="test", hours_enabled=False)
    checks = {c.name: c for c in check_product(athena, "flywp")}
    assert checks["alone mode set"].ok is False


# ----- nobody_on ------------------------------------------------------------------------------------------------------


def test_nobody_on_needs_saved_hours_and_not_alone_mode(tmp_path, monkeypatch):
    athena, ids = build(tmp_path, monkeypatch, on=False)
    night, day = MON + timedelta(hours=20), MON + timedelta(hours=10)
    assert not coverage.alone(athena, "flywp", night)  # alone mode is off, and nobody_on doesn't ask it
    assert coverage.nobody_on(athena, "flywp", night) and not coverage.nobody_on(athena, "flywp", day)
    update_profile(athena.db, ids["ana"], by="test", hours_enabled=False)
    assert coverage.nobody_on(athena, "flywp", night)  # Imon's are saved still
    monkeypatch.setattr(coverage, "covering", lambda *a: [])
    assert not coverage.nobody_on(athena, "flywp", night)


def test_default_hours_are_not_known_hours(tmp_path, monkeypatch):
    athena, _ = build(tmp_path, monkeypatch, on=False)
    kim, _ = athena.accounts.create(email="kim@example.com", role="engineer", name="Kim", by=CLI)
    monkeypatch.setattr(coverage, "covering", lambda *a: [athena.identity.get(kim.id)])
    night = MON + timedelta(hours=23)
    assert not coverage.nobody_on(athena, "flywp", night)
    update_profile(athena.db, kim.id, by="test", timezone="UTC")  # saving another field stores the default hours too
    assert not coverage.nobody_on(athena, "flywp", night)
    update_profile(athena.db, kim.id, by="test", schedule=days("mon tue wed thu fri", "09:00", "17:00"))
    assert coverage.nobody_on(athena, "flywp", night)
    assert not coverage.nobody_on(athena, "flywp", MON + timedelta(hours=12))
