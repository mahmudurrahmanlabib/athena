"""Working hours, the editor (round 6): one form for Your account → Working hours (/account/hours, web/profile.py) and the
first-day step (/welcome/hours, web/agent.py). Template templates/_hours_fields.html, with static/hours.js (add and remove
ranges, copy to all days, the live summary and checks) and static/hours.css. It works without the script.

Posted fields
- schedule_form=1              this editor. A form without it is an older page still open in a tab: it posts days[],
                               hours.start/end (or start/end), weekends, weekend_days[], weekend_hours.start/end, and is
                               read the old way (update_profile applies those to the schedule).
- hours_enabled=on             the "Enable working hours" switch
- day=mon … day=sun            the days they work (the round pills), any combination
- mon.start, mon.end           one pair per time range of that day, in order (1 to 3); an end before the start runs past
                               midnight
- mon.location                 "", office, home or other; mon.location_other is the place when it's other
- timezone, briefing_lead      the briefing comes 30, 15 or 0 minutes before their usual start
"""

from __future__ import annotations

from itertools import zip_longest
from typing import TYPE_CHECKING, Any

from .. import agent_setup as setup
from ..profile import (
    DAY_NAMES,
    DAY_SHORT,
    DAYS,
    DEFAULT_RANGE,
    LOCATIONS,
    MAX_RANGES,
    WEEKDAYS,
    Profile,
    ProfileError,
    clean_schedule,
    normalize_schedule,
)

if TYPE_CHECKING:
    from ..runtime import Athena

LOCATION_CHOICES = (("", "No place set"), ("office", LOCATIONS["office"]), ("home", LOCATIONS["home"]),
                    ("other", "Somewhere else…"))


def _val(form: Any, key: str) -> str:
    return str(form.get(key, "") or "").strip()


def _list(form: Any, key: str) -> list[str]:
    if hasattr(form, "getlist"):
        return [str(x) for x in form.getlist(key)]
    value = form.get(key)
    return [str(x) for x in value] if isinstance(value, (list, tuple)) else ([str(value)] if value else [])


def typed_schedule(form: Any) -> dict[str, Any]:
    """The days picked in the form with their ranges and place, exactly as typed (blank ranges dropped)."""
    picked = set(_list(form, "day"))
    out: dict[str, Any] = {}
    for d in DAYS:
        if d not in picked:
            continue
        pairs = zip_longest(_list(form, f"{d}.start"), _list(form, f"{d}.end"), fillvalue="")
        ranges = [{"start": s.strip(), "end": e.strip()} for s, e in pairs if s.strip() or e.strip()]
        where = _val(form, f"{d}.location")
        out[d] = {"ranges": ranges, "location": _val(form, f"{d}.location_other") if where == "other" else where}
    return out


def hours_changes(form: Any) -> dict[str, Any]:
    """update_profile changes from a posted hours form. ProfileError, in words, for an empty week or a bad range."""
    if not _val(form, "schedule_form"):
        return _legacy_changes(form)
    enabled = _val(form, "hours_enabled") in ("on", "true", "1")
    changes: dict[str, Any] = {"hours_enabled": enabled, "timezone": _val(form, "timezone") or "UTC"}
    typed = typed_schedule(form)
    if enabled:
        if not typed:
            raise ProfileError("pick at least one day you work, or turn working hours off")
        changes["schedule"] = clean_schedule(typed)
    elif typed:  # hours off: keep the days they set, when they still add up, for when they turn hours back on
        try:
            changes["schedule"] = clean_schedule(typed)
        except ProfileError:
            pass
    usual = Profile(schedule=changes.get("schedule") or {}).usual_start()
    lead = _lead(form)
    if usual and lead is not None:
        changes["briefing_at"] = setup.briefing_at(usual, lead)
    return changes


def _lead(form: Any) -> int | None:
    try:
        lead = int(_val(form, "briefing_lead") or 15)
    except ValueError:
        return None
    return lead if lead in (0, 15, 30) else None


def _legacy_changes(form: Any) -> dict[str, Any]:
    """The form before round 6: Mon–Fri days with one range, and weekends with their own."""
    start, end = _val(form, "hours.start") or _val(form, "start"), _val(form, "hours.end") or _val(form, "end")
    changes: dict[str, Any] = {"timezone": _val(form, "timezone") or "UTC",
                               "days": [d for d in _list(form, "days") if d in WEEKDAYS],
                               "hours": {"start": start, "end": end},
                               "weekends": _val(form, "weekends") in ("on", "true", "1")}
    if changes["weekends"]:
        changes["weekend_days"] = [d for d in _list(form, "weekend_days") if d in DAYS[5:]]
        changes["weekend_hours"] = {"start": _val(form, "weekend_hours.start") or _val(form, "weekend_start"),
                                    "end": _val(form, "weekend_hours.end") or _val(form, "weekend_end")}
    if not changes["days"] and not changes.get("weekend_days"):
        raise ProfileError("pick the days you work")
    lead = _lead(form)
    if _val(form, "briefing_at"):
        changes["briefing_at"] = _val(form, "briefing_at")
    elif lead is not None and start:
        try:
            changes["briefing_at"] = setup.briefing_at(start, lead)
        except ProfileError:
            pass
    return changes


def preview(saved: Profile, form: Any) -> Profile:
    """What the person typed, shown back after a refusal (not saved): broken ranges are left out of the numbers."""
    data = saved.to_dict()
    if _val(form, "schedule_form"):
        data.update(timezone=_val(form, "timezone") or saved.timezone, hours_enabled=_val(form, "hours_enabled") == "on",
                    schedule=normalize_schedule(typed_schedule(form)))
    return Profile.from_dict(data)


def day_rows(saved: Profile, form: Any = None) -> list[dict[str, Any]]:
    """The seven rows of the editor: whether the day is on, its ranges (a day off shows the usual ones, ready to turn
    on), and its place. From the saved profile, or from what was typed when a save was refused."""
    sched = saved.schedule or {}
    usual = next((sched[d]["ranges"] for d in DAYS if d in sched), [dict(DEFAULT_RANGE)])
    typed = typed_schedule(form) if form is not None and _val(form, "schedule_form") else None
    rows = []
    for d in DAYS:
        if typed is not None:
            on = d in typed
            ranges = (typed.get(d) or {}).get("ranges") or [dict(r) for r in usual]
            where = _val(form, f"{d}.location")
            other = _val(form, f"{d}.location_other") if where == "other" else ""
        else:
            on = d in sched
            ranges = [dict(r) for r in (sched[d]["ranges"] if on else usual)]
            place = saved.location_on(d)
            where = place if place in ("", *LOCATIONS) else "other"
            other = place if where == "other" else ""
        rows.append({"key": d, "letter": DAY_NAMES[d][0], "short": DAY_SHORT[d], "name": DAY_NAMES[d], "on": on,
                     "ranges": ranges[:MAX_RANGES], "location": where, "other": other})
    return rows


def hours_fields(athena: Athena, saved: Profile, form: Any = None, *, error: str = "") -> dict[str, Any]:
    """The context templates/_hours_fields.html needs, on /welcome/hours and /account/hours. `form` is what was posted
    when a save was refused, shown back with `error`."""
    from zoneinfo import available_timezones

    shown = preview(saved, form) if form is not None else saved
    zones = sorted(z for z in available_timezones() if "/" in z and not z.startswith(("Etc/", "SystemV/", "posix/", "right/")))
    lead = _lead(form) if form is not None else None
    return {"profile": shown, "rows": day_rows(saved, form), "zones": ["UTC", *zones], "week": _safe_week(shown),
            "lead": lead if lead is not None else _safe_lead(shown), "locations": LOCATION_CHOICES,
            "max_ranges": MAX_RANGES, "hours_error": error,
            "tz_detect": not saved.onboarding_done("hours") and saved.timezone == "UTC" and form is None,
            "hello_on": athena.config.feature("hello_athena")}


def person_hours(profile: Profile, at: Any = None) -> dict[str, Any]:
    """Someone's hours to read, not change (an Admin on Settings → People): each day, the total, on shift now."""
    days = profile.working_days()
    return {"enabled": profile.hours_enabled, "summary": profile.summary(), "timezone": profile.timezone,
            "on_shift": profile.on_shift(at), "rows": setup.week_summary(profile)["rows"] if days else [],
            "off_days": [DAY_NAMES[d] for d in DAYS if d not in days] if profile.hours_enabled and days else []}


def sentence(text: str) -> str:
    text = text.strip()
    text = (text[:1].upper() + text[1:]) if text else text
    return text if not text or text.endswith((".", "!", "?")) else text + "."


def _safe_week(profile: Profile) -> dict[str, Any] | None:
    try:
        return setup.week_summary(profile)
    except ProfileError:
        return None


def _safe_lead(profile: Profile) -> int:
    try:
        return setup.briefing_lead(profile)
    except ProfileError:
        return 15

