"""'Hello Athena': opt-in DMs with each teammate, their shift briefing with quests, nudges, and the handoff note.

Everything here is computed from the database in code: who is linked, their hours, which quests they get, the counts in
a briefing or handoff. The model writes none of it. Athena only ever starts a DM with someone who opted in, and only
during their hours (the handoff note goes out in the hour after a shift ends).

Phase 1 links people to reviewers in athena.yaml (athena.identity). Multi-user accounts (R15) replace that link later.
"""

from __future__ import annotations

import hashlib
import logging
import re
import secrets
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError

from . import permissions
from .connectors.chat_bot import Button, ChatBot, ChatMessage, Field, Row, private
from .db import Approval, Case, Draft, Knowledge, QuestLog, ScheduledJob, TeamMember, now
from .events import OPEN_STATUSES
from .goals import QUEST_POINTS, log_quest
from .helpdesk import brought_in_quiet
from .scope import Scope, scope_for

if TYPE_CHECKING:
    from .identity import Principal
    from .runtime import Athena

log = logging.getLogger("athena.team")

# Points per quest kind come from goals.py: only outcomes earn points, so approving, first responses and follow-ups
# earn nothing on their own (decision 6). The console's quests (goals.quests_for) use the same rows and keys.
POINTS = QUEST_POINTS
MAX_QUESTS = 10
NOTIFY_LEVELS = ("all", "important", "briefing")
DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
HANDOFF_GRACE = timedelta(hours=1)
INVITE_DAYS = 7
SETUP_DIALOG = "athena_setup_hours"
FOREVER = datetime(9999, 1, 1)

HELP = ("Here's what I understand in this DM:\n"
        "- `hello athena`: set up (or redo) your briefings\n"
        "- `settings`: see and change your hours, briefing time and notifications\n"
        "- `pause`, or `pause 2h` / `pause 3d`: no messages from me until you `resume` or the time is up\n"
        "- `quiet`: only the start-of-shift briefing and the handoff note\n"
        "- `resume`: back to normal\n"
        "- `stop`: I won't message you first again until you say hello\n"
        "- `code ABCD-EFGH`: link your account with an invite code from an admin\n"
        "Anything else is a question for me.")


def _ref(case: Case) -> str:
    """How a person knows the case: the helpdesk's number (FreeScout #12345) when there is one (round 10)."""
    return f"#{case.external_number}" if case.external_number else case.id


@dataclass
class Quest:
    key: str
    kind: str
    title: str
    ref: str
    url: str | None = None
    draft_value: str | None = None  # revision:hash16 of the draft the quest names, pinned on its Approve button

    @property
    def points(self) -> int:
        return POINTS[self.kind]


# ----- small parsers -----------------------------------------------------------------------


def parse_days(text: str) -> list[int]:
    """'mon-fri', 'sun-thu', 'mon,wed,fri' -> datetime.weekday() numbers."""
    out: list[int] = []
    for part in re.split(r"[,\s]+", text.strip().lower()):
        if not part:
            continue
        a, _, b = part.partition("-")
        if a[:3] not in DAYS or (b and b[:3] not in DAYS):
            raise ValueError(f"'{part}' isn't a day or range of days (mon, tue, ... or mon-fri)")
        start, end = DAYS.index(a[:3]), DAYS.index((b or a)[:3])
        span = (end - start) % 7
        out += [(start + i) % 7 for i in range(span + 1) if (start + i) % 7 not in out]
    if not out:
        raise ValueError("name at least one working day")
    return out


def parse_time(text: str) -> str:
    m = re.fullmatch(r"\s*(\d{1,2})(?::(\d{2}))?\s*", text)
    if not m or int(m.group(1)) > 23 or int(m.group(2) or 0) > 59:
        raise ValueError(f"'{text}' isn't a time like 09:00")
    return f"{int(m.group(1)):02d}:{int(m.group(2) or 0):02d}"


def parse_zone(text: str) -> str:
    try:
        ZoneInfo(text.strip())
    except (ZoneInfoNotFoundError, ValueError):
        raise ValueError(f"'{text}' isn't a time zone like Asia/Dhaka or Europe/Berlin") from None
    return text.strip()


def days_text(days: list[int]) -> str:
    return ", ".join(DAYS[d].title() for d in sorted(days)) or "none"


def _minutes(hhmm: str) -> int:
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def local(member: TeamMember, at: datetime) -> datetime:
    """`at` (naive UTC, like everything in the database) in the member's time zone."""
    return at.replace(tzinfo=UTC).astimezone(ZoneInfo(member.timezone))


def shift_minutes(member: TeamMember, weekday: int) -> tuple[int, int]:
    """(start, end) in local minutes on a weekday. Weekends may have their own hours (`setup.weekend_hours`, copied from
    the person's profile by agent_setup.sync_team_member)."""
    weekend = (member.setup or {}).get("weekend_hours") if weekday >= 5 else None
    if isinstance(weekend, dict) and weekend.get("start") and weekend.get("end"):
        return _minutes(weekend["start"]), _minutes(weekend["end"])
    return _minutes(member.work_start), _minutes(member.work_end)


def day_ranges(member: TeamMember, weekday: int) -> list[tuple[int, int]]:
    """The ranges that start on a weekday, in local minutes from that midnight (an overnight one ends past 1440), earliest
    first. From the person's own schedule when their profile was copied here (`setup.schedule`, by
    agent_setup.sync_team_member: any days, split and overnight shifts), else the DM's own days with one start and end."""
    schedule = (member.setup or {}).get("schedule")
    if isinstance(schedule, dict):
        out = []
        for pair in schedule.get(str(weekday)) or []:
            try:
                s, e = _minutes(pair[0]), _minutes(pair[1])
            except (TypeError, ValueError, IndexError):
                continue
            out.append((s, e if e > s else e + 1440))
        return sorted(out)
    if weekday not in member.work_days:
        return []
    start, end = shift_minutes(member, weekday)
    return [(start, end)] if end > start else []


def overnight_tail(member: TeamMember, weekday: int) -> list[tuple[int, int]]:
    """Yesterday's overnight ranges as they run into this weekday: (0, end)."""
    return [(0, e - 1440) for _, e in day_ranges(member, (weekday - 1) % 7) if e > 1440]


def on_shift(member: TeamMember, at: datetime) -> bool:
    t = local(member, at)
    minute = t.hour * 60 + t.minute
    return any(s <= minute < e for s, e in overnight_tail(member, t.weekday()) + day_ranges(member, t.weekday()))


def paused(member: TeamMember, at: datetime) -> bool:
    return member.paused_until is not None and member.paused_until > at


def _utc(day: date, hhmm: str, tz: str) -> datetime:
    h, m = map(int, hhmm.split(":"))
    return datetime(day.year, day.month, day.day, h, m, tzinfo=ZoneInfo(tz)).astimezone(UTC).replace(tzinfo=None)


class TeamDesk:
    def __init__(self, athena: Athena):
        self.athena = athena
        self.db = athena.db
        self.config = athena.config

    # ----- members and links ------------------------------------------------------------

    def member(self, surface: str, user: str) -> TeamMember | None:
        with self.db.session() as s:
            return s.scalars(select(TeamMember).where(TeamMember.surface == surface, TeamMember.chat_user_id == user)).first()

    def linked(self, surface: str, user: str) -> str | None:
        """The principal a chat user linked with an invite code, if any."""
        m = self.member(surface, user)
        return m.principal_id if m is not None and (m.setup or {}).get("linked_by") == "code" else None

    def _save(self, member_id: str, **fields: Any) -> TeamMember:
        with self.db.session() as s:
            m = s.get(TeamMember, member_id)
            if {"work_days", "work_start", "work_end"} & set(fields) and "setup" not in fields:
                # hours typed in the DM take over from the copy of their profile's schedule
                m.setup = {k: v for k, v in (m.setup or {}).items() if k != "schedule"}
            for k, v in fields.items():
                setattr(m, k, v)
            return m

    def _step(self, member: TeamMember, step: str, **extra: Any) -> TeamMember:
        return self._save(member.id, setup={**(member.setup or {}), "step": step, **extra})

    def invite(self, principal_id: str) -> str:
        """A one-time code an admin gives someone whose chat account can't be matched by id or email."""
        if self.athena.identity.get(principal_id) is None:
            raise ValueError(f"'{principal_id}' is not a reviewer in athena.yaml")
        raw = secrets.token_hex(4).upper()
        code = f"{raw[:4]}-{raw[4:]}"
        self.db.kv_set("team_invite", hashlib.sha256(code.encode()).hexdigest(),
                       {"principal_id": principal_id, "expires": (now() + timedelta(days=INVITE_DAYS)).isoformat()})
        return code

    def redeem(self, code: str) -> str | None:
        key = hashlib.sha256(code.strip().upper().encode()).hexdigest()
        entry = self.db.kv_get("team_invite", key)
        if not entry or entry.get("used") or entry["expires"] < now().isoformat():
            return None
        self.db.kv_set("team_invite", key, {**entry, "used": now().isoformat()})
        return entry["principal_id"]

    def members(self) -> list[TeamMember]:
        with self.db.session() as s:
            return list(s.scalars(select(TeamMember).order_by(TeamMember.created_at)))

    # ----- the DM -----------------------------------------------------------------------

    async def on_dm(self, bot: ChatBot, msg: ChatMessage) -> bool:
        """Handle setup and DM commands. False means it's a question for Athena."""
        text = re.sub(r"\s+", " ", msg.text.strip())
        word = text.lower().rstrip("!.?")
        member = self.member(bot.surface, msg.user)
        if re.fullmatch(r"(hello|hi|hey),? athena", word):
            await self.start(bot, msg)
            return True
        m = re.fullmatch(r"(?:code|link) ([A-Za-z0-9]{4}-?[A-Za-z0-9]{4})", text)
        if m:
            await self._code(bot, msg, member, m.group(1))
            return True
        if member is None:
            return False
        say = lambda t, rows=None: self._say(bot, msg.channel, t, rows)  # noqa: E731
        if word == "help":
            await say(HELP)
        elif word == "settings":
            await say(self._settings_text(member), self._settings_rows())
        elif word.startswith("pause"):
            until = self._pause_until(word[5:].strip())
            if until is None:
                await say("Say `pause`, `pause 2h` or `pause 3d`.")
            else:
                self._save(member.id, paused_until=until)
                await say("Paused. I won't message you first until you say `resume`." if until == FOREVER
                          else f"Paused until {local(member, until):%a %H:%M} your time. Say `resume` to come back sooner.")
        elif word == "quiet":
            setup = {**(member.setup or {}), "loud_level": member.notify_level}
            self._save(member.id, notify_level="briefing", setup=setup)
            await say("Quiet mode: only your start-of-shift briefing and the handoff note. Say `resume` to undo it.")
        elif word == "resume":
            level = (member.setup or {}).get("loud_level") or member.notify_level
            self._save(member.id, paused_until=None, notify_level=level)
            await say(f"Back on: notifications are set to *{level}*." if member.opted_in_at else "Say `hello athena` to finish setting up.")
        elif word == "stop":
            self._save(member.id, opted_in_at=None, paused_until=None)
            await say("Stopped. I won't message you first again. Say `hello athena` any time to start over.")
        elif word.startswith("set "):
            await self._set(bot, msg, member, text[4:])
        elif word == "confirm" and (member.setup or {}).get("step") == "confirm":
            await self._confirm(bot, msg.channel, member)
        else:
            return False
        return True

    async def _say(self, bot: ChatBot, channel: str, text: str, rows: list[Row] | None = None) -> None:
        await bot.post(channel, bot.markup(text), rows=rows)

    def _ensure_member(self, bot: ChatBot, msg: ChatMessage) -> TeamMember:
        if self.member(bot.surface, msg.user) is None:
            try:
                with self.db.session() as s:
                    s.add(TeamMember(surface=bot.surface, connector=bot.name, chat_user_id=msg.user, dm_channel=msg.channel,
                                     timezone=self.config.timezone or "UTC"))
            except IntegrityError:
                pass  # created by a click a moment ago
        member = self.member(bot.surface, msg.user)
        assert member is not None
        return self._save(member.id, dm_channel=msg.channel, connector=bot.name)

    async def start(self, bot: ChatBot, msg: ChatMessage) -> None:
        member = self._ensure_member(bot, msg)
        who = await bot.principal(msg.user)
        if who is None:
            self._step(member, "link")
            await self._say(bot, msg.channel, "Hello! I couldn't match your account to a reviewer by your user id or email. "
                            "Ask an admin for an invite code (`athena team invite <reviewer>`), then send it here as `code ABCD-EFGH`.")
            return
        member = self._save(member.id, principal_id=who.id)
        await self._ask_hours(bot, msg.channel, member, who)

    async def _code(self, bot: ChatBot, msg: ChatMessage, member: TeamMember | None, code: str) -> None:
        principal_id = self.redeem(code if "-" in code else f"{code[:4]}-{code[4:]}")
        if principal_id is None:
            self.db.audit(self.config.organization_id, f"{bot.surface}:{msg.user}", "team.invite_refused", via=bot.surface)
            await self._say(bot, msg.channel, "That code isn't valid (or was used, or expired). Ask an admin for a new one.")
            return
        member = self._ensure_member(bot, msg)
        member = self._save(member.id, principal_id=principal_id, setup={**(member.setup or {}), "linked_by": "code"})
        self.db.audit(self.config.organization_id, principal_id, "team.linked", surface=bot.surface, chat_user=msg.user, via="invite_code")
        who = self.athena.identity.get(principal_id)
        await self._ask_hours(bot, msg.channel, member, who)

    async def _ask_hours(self, bot: ChatBot, channel: str, member: TeamMember, who: Principal | None) -> None:
        self._step(member, "hours")
        name = who.display_name if who else member.principal_id
        await self._say(bot, channel, f"Hi {name}! I'll send you a short briefing at the start of each shift, a few nudges "
                        "while you work, and a handoff note at the end. First, your hours:\n\n" + self._hours_text(member),
                        [Row("", [Button("Keep these", "athena_setup_keep", member.id, style="primary"),
                                  Button("Change…", "athena_setup_change", member.id)])])

    def _hours_text(self, m: TeamMember) -> str:
        schedule = (m.setup or {}).get("schedule")
        if isinstance(schedule, dict):  # their profile's week (any days, a range or more each)
            from .profile import describe_schedule, normalize_schedule

            week = describe_schedule(normalize_schedule({int(k): v for k, v in schedule.items() if str(k).isdigit()}))
            return f"- Time zone: *{m.timezone}*\n- Hours: *{week}*\n- Briefing at: *{m.briefing_time}*"
        return (f"- Time zone: *{m.timezone}*\n- Working days: *{days_text(m.work_days)}*\n"
                f"- Hours: *{m.work_start}–{m.work_end}*\n- Briefing at: *{m.briefing_time}*")

    def _settings_text(self, m: TeamMember) -> str:
        state = "paused" if m.paused_until and m.paused_until > now() else ("on" if m.opted_in_at else "not set up")
        return f"Your settings ({state}):\n{self._hours_text(m)}\n- Notifications: *{m.notify_level}*"

    @staticmethod
    def _settings_rows() -> list[Row]:
        return [Row("", [Button("Change hours…", "athena_setup_change", ""), Button("Notifications…", "athena_setup_keep", "")])]

    async def _ask_notify(self, bot: ChatBot, channel: str, member: TeamMember) -> None:
        self._step(member, "notify")
        await self._say(bot, channel, "How much should I tell you during your shift?",
                        [Row("", [Button("Everything", "athena_setup_notify", "all"),
                                  Button("Important only", "athena_setup_notify", "important", style="primary"),
                                  Button("Briefing only", "athena_setup_notify", "briefing")])])

    async def _ask_confirm(self, bot: ChatBot, channel: str, member: TeamMember) -> None:
        member = self._step(member, "confirm")
        await self._say(bot, channel, "All set?\n" + self._settings_text(member).split("\n", 1)[1],
                        [Row("", [Button("Confirm", "athena_setup_confirm", member.id, style="primary"),
                                  Button("Start over", "athena_setup_restart", member.id)])])

    async def _confirm(self, bot: ChatBot, channel: str, member: TeamMember) -> None:
        if not member.principal_id:
            await self._say(bot, channel, "You aren't linked to a reviewer yet. Say `hello athena` to start.")
            return
        member = self._save(member.id, opted_in_at=member.opted_in_at or now(), paused_until=None,
                            setup={**(member.setup or {}), "step": "done"})
        self.db.audit(self.config.organization_id, member.principal_id, "team.opted_in", surface=member.surface)
        await self._say(bot, channel, f"Done. Your first briefing comes at {member.briefing_time} ({member.timezone}) on your next "
                        "working day. Say `help` for what you can tell me, or `stop` to opt out.")

    async def _set(self, bot: ChatBot, msg: ChatMessage, member: TeamMember, rest: str) -> None:
        """Typed settings: `set timezone Asia/Dhaka`, `set days sun-thu`, `set hours 9-18`, `set briefing 9:15`, `set notify all`."""
        what, _, value = rest.strip().partition(" ")
        try:
            fields = self._parse_setting(what.lower(), value)
        except ValueError as e:
            await self._say(bot, msg.channel, f"{e}. Try `set timezone Asia/Dhaka`, `set days sun-thu`, `set hours 09:00-18:00`, "
                            "`set briefing 09:15` or `set notify important`.")
            return
        member = self._save(member.id, **fields)
        if (member.setup or {}).get("step") in ("hours", "notify", "confirm"):
            await self._ask_confirm(bot, msg.channel, member)
        else:
            await self._say(bot, msg.channel, "Saved.\n" + self._settings_text(member))

    @staticmethod
    def _parse_setting(what: str, value: str) -> dict[str, Any]:
        if what in ("timezone", "tz", "zone"):
            return {"timezone": parse_zone(value)}
        if what == "days":
            return {"work_days": parse_days(value)}
        if what == "hours":
            start, _, end = value.partition("-")
            fields = {"work_start": parse_time(start), "work_end": parse_time(end)}
            if _minutes(fields["work_end"]) <= _minutes(fields["work_start"]):
                raise ValueError("the shift has to end after it starts (overnight shifts aren't supported yet)")
            return fields
        if what == "briefing":
            return {"briefing_time": parse_time(value)}
        if what in ("notify", "notifications"):
            if value.strip().lower() not in NOTIFY_LEVELS:
                raise ValueError("notifications are all, important, or briefing")
            return {"notify_level": value.strip().lower()}
        raise ValueError(f"I can't set '{what}'")

    def _pause_until(self, arg: str) -> datetime | None:
        if not arg:
            return FOREVER
        m = re.fullmatch(r"(\d{1,3})\s*([hd])", arg)
        if not m:
            return None
        return now() + (timedelta(hours=int(m.group(1))) if m.group(2) == "h" else timedelta(days=int(m.group(1))))

    # ----- buttons and forms --------------------------------------------------------------

    async def on_action(self, bot: ChatBot, *, user: str, action: str, value: str, channel: str, message_id: str,
                        trigger: str | None) -> None:
        member = self.member(bot.surface, user)
        if member is None:
            return
        if action == "athena_setup_keep":
            await self._ask_notify(bot, channel, member)
        elif action == "athena_setup_change":
            fields = [Field("timezone", "Time zone", member.timezone, "Like Asia/Dhaka or Europe/Berlin"),
                      Field("days", "Working days", "-".join(DAYS[d] for d in (member.work_days[0], member.work_days[-1]))
                            if member.work_days else "mon-fri", "Like mon-fri, sun-thu, or mon,wed,fri"),
                      Field("hours", "Hours", f"{member.work_start}-{member.work_end}", "Like 09:00-18:00"),
                      Field("briefing", "Briefing time", member.briefing_time, "When your start-of-shift briefing arrives")]
            if not trigger or not await bot.open_dialog(trigger, SETUP_DIALOG, "Your hours", fields, {"channel": channel}):
                await self._say(bot, channel, "Type your hours like this: `set timezone Asia/Dhaka`, `set days sun-thu`, "
                                "`set hours 09:00-18:00`, `set briefing 09:15`.")
        elif action == "athena_setup_notify" and value in NOTIFY_LEVELS:
            member = self._save(member.id, notify_level=value)
            if (member.setup or {}).get("step") == "done":
                await self._say(bot, channel, f"Notifications set to *{value}*.")
            else:
                await self._ask_confirm(bot, channel, member)
        elif action == "athena_setup_confirm":
            await self._confirm(bot, channel, member)
        elif action == "athena_setup_restart":
            await self._ask_hours(bot, channel, member, self.athena.identity.get(member.principal_id))
        elif action.startswith("athena_quest_"):
            await self._quest_action(bot, member, user, action.removeprefix("athena_quest_"), value, channel)
        elif action in ("athena_sla_take", "athena_sla_mine", "athena_sla_pass"):
            await self._sla_action(bot, member, action.removeprefix("athena_sla_"), value, channel)

    async def _sla_action(self, bot: ChatBot, member: TeamMember, verb: str, case_id: str, channel: str) -> None:
        """Take it, I'm on it, Not me on an SLA nudge (owner_sla.py)."""
        from . import owner_sla

        try:
            if verb == "take":
                said = await owner_sla.take(self.athena, case_id, member.principal_id)
            elif verb == "mine":
                said = owner_sla.claim(self.athena, case_id, member.principal_id)
            else:
                said = await owner_sla.pass_on(self.athena, case_id, member.principal_id)
        except owner_sla.SlaError as e:
            said = str(e)
        await self._say(bot, channel, said)

    def check_dialog(self, callback: str, values: dict[str, str]) -> dict[str, str]:
        if callback != SETUP_DIALOG:
            return {}
        errors = {}
        for name, value in values.items():
            try:
                self._parse_setting(name, value)
            except ValueError as e:
                errors[name] = str(e)
        return errors

    async def on_dialog(self, bot: ChatBot, *, user: str, callback: str, values: dict[str, str], meta: dict[str, Any]) -> dict[str, str]:
        member = self.member(bot.surface, user)
        if callback != SETUP_DIALOG or member is None:
            return {}
        errors = self.check_dialog(callback, values)
        if errors:
            return errors
        fields: dict[str, Any] = {}
        for name, value in values.items():
            fields.update(self._parse_setting(name, value))
        member = self._save(member.id, **fields)
        channel = meta.get("channel") or member.dm_channel
        if (member.setup or {}).get("step") == "done":
            await self._say(bot, channel, "Saved.\n" + self._settings_text(member))
        else:
            await self._ask_notify(bot, channel, member)
        return {}

    # ----- quests -------------------------------------------------------------------------

    def quests(self, who: Principal, at: datetime, member: TeamMember) -> list[Quest]:
        """Today's quests for one person, from the records: drafts they may approve, their cases near the SLA,
        follow-ups due today, and knowledge to verify. A ticket brought in from the helpdesk while its customer was
        already waiting (issue #180) gives no quest until the customer writes again: its held draft and its first
        response are counted in the briefing's line and the team's day notice instead."""
        org, policy = self.config.organization_id, self.config.policy
        base = self.config.web.public_url.rstrip("/")
        day_end = _utc(local(member, at).date() + timedelta(days=1), "00:00", member.timezone)
        out: list[Quest] = []
        scope = scope_for(who)  # PRD R18: only their teams' products
        with self.db.session() as s:
            for d in s.scalars(_drafts_in(scope, select(Draft).where(Draft.status == "pending", Draft.required_level <= who.max_level))
                               .order_by(Draft.created_at)):
                if len(out) >= MAX_QUESTS:
                    break
                if self.athena.dispatcher.card_held(d):
                    continue
                out.append(Quest(f"approval:{d.id}", "approval", f"Approve or reject {d.kind} {d.id} r{d.revision}"
                                 + (f" on {d.case_id}" if d.case_id else ""), d.id, f"{base}/drafts/{d.id}",
                                 f"{d.revision}:{d.content_hash[:16]}"))
            mine = self._mine(who)
            near = at - timedelta(minutes=policy.first_response_minutes / 2)
            due = 0
            for c in s.scalars(scope.filter_cases(select(Case).where(Case.org_id == org, Case.kind == "customer", Case.status.in_(OPEN_STATUSES),
                                                                     Case.first_response_at.is_(None), Case.created_at <= near, mine))
                               .order_by(Case.created_at)):
                if due >= MAX_QUESTS:
                    break
                if brought_in_quiet(c):
                    continue
                due += 1
                out.append(Quest(f"sla:{c.id}", "sla", f"First response on {_ref(c)} \"{c.title[:80]}\" is due", c.id, f"{base}/cases/{c.id}"))
            for job, case in s.execute(scope.filter_cases(select(ScheduledJob, Case).join(Case, Case.id == ScheduledJob.case_id).where(
                    ScheduledJob.status == "pending", ScheduledJob.kind.in_(("followup_1", "followup_2")),
                    ScheduledJob.due_at < day_end, mine)).order_by(ScheduledJob.due_at).limit(MAX_QUESTS)):
                out.append(Quest(f"followup:{job.id}", "followup", f"Follow-up on {_ref(case)} \"{case.title[:80]}\" goes out today",
                                 job.id, f"{base}/cases/{case.id}"))
            background = getattr(self.athena, "background", None)
            waiting = background.waiting() if background is not None and permissions.allows(who, "work_cases") else []
            if waiting:  # Settings → Background is waiting for engineers: the cases Athena didn't work itself (PRD R17)
                for c in s.scalars(scope.filter_cases(select(Case).where(Case.id.in_(waiting))).limit(MAX_QUESTS)):
                    out.append(Quest(f"work:{c.id}", "work", f"Work {_ref(c)} \"{c.title[:80]}\" in your Claude (Athena is waiting)", c.id,
                                     f"{base}/cases/{c.id}"))
            if permissions.allows(who, "knowledge"):
                for k in s.scalars(scope.filter_knowledge(select(Knowledge).where(Knowledge.org_id == org, Knowledge.status == "proposed"))
                                   .order_by(Knowledge.created_at).limit(3)):
                    out.append(Quest(f"knowledge:{k.id}", "knowledge", f"Verify or reject knowledge \"{k.title[:80]}\"", k.id, f"{base}/knowledge"))
        return out[:MAX_QUESTS]

    @staticmethod
    def _mine(who: Principal) -> Any:
        """Cases that are someone's to answer: assigned to them, and for leads also the unassigned ones."""
        if permissions.triages_unassigned(who):
            return or_(Case.assignee == who.id, Case.assignee.is_(None))
        return Case.assignee == who.id

    def _log_quests(self, who: Principal, day: str, quests: list[Quest]) -> dict[str, QuestLog]:
        for q in quests:
            log_quest(self.db, who.id, day, q.key, q.kind, q.ref, q.title, q.points)
        with self.db.session() as s:
            return {r.quest_key: r for r in s.scalars(select(QuestLog).where(QuestLog.principal_id == who.id, QuestLog.day == day))}

    def _still_open(self, q: QuestLog) -> bool:
        """Whether the work behind a quest is still waiting. A quest is only done when the record says so."""
        with self.db.session() as s:
            if q.kind == "approval":
                d = s.get(Draft, q.ref)
                return d is not None and d.status == "pending"
            if q.kind == "sla":
                c = s.get(Case, q.ref)
                return c is not None and c.first_response_at is None and c.status in OPEN_STATUSES
            if q.kind == "followup":
                j = s.get(ScheduledJob, q.ref)
                return j is not None and j.status == "pending"
            if q.kind == "knowledge":
                k = s.get(Knowledge, q.ref)
                return k is not None and k.status == "proposed"
            if q.kind == "work":
                c = s.get(Case, q.ref)
                return c is not None and c.needs_attention
        return False

    async def _quest_action(self, bot: ChatBot, member: TeamMember, user: str, verb: str, value: str, channel: str) -> None:
        value, _, pinned = value.partition(":")  # Approve carries revision:hash16 after the quest's id
        with self.db.session() as s:
            q = s.get(QuestLog, value)
        if q is None or q.principal_id != member.principal_id:
            await self._say(bot, channel, "That quest isn't yours.")
            return
        if verb == "approve" and q.kind == "approval":
            rev, _, shown = pinned.partition(":")
            done, outcome = await bot.decision(user, "approve", q.ref, int(rev) if rev.isdigit() else 0, content_hash=shown)
            if done:
                self._finish(q)
            await self._say(bot, channel, outcome + (f" (+{q.points} points)" if done and q.points else ""))
        elif verb == "snooze":
            with self.db.session() as s:
                s.get(QuestLog, q.id).status = "snoozed"
            await self._say(bot, channel, f"Snoozed \"{q.title}\" for today.")
        elif verb == "done":
            if q.status == "done":
                await self._say(bot, channel, "Already done.")
            elif self._still_open(q):
                await self._say(bot, channel, f"\"{q.title}\" still looks open. Use Open or Approve, then mark it done.")
            else:
                self._finish(q)
                await self._say(bot, channel, "Nice." + (f" +{q.points} points." if q.points else ""))

    def _finish(self, q: QuestLog) -> None:
        with self.db.session() as s:
            row = s.get(QuestLog, q.id)
            if row.status != "done":
                row.status, row.done_at = "done", now()

    def _close_finished(self, who: Principal, day: str) -> None:
        """Earlier days' open quests whose work is finished expire, without points. Points come from Approve or Done."""
        with self.db.session() as s:
            rows = list(s.scalars(select(QuestLog).where(QuestLog.principal_id == who.id, QuestLog.status == "open",
                                                         QuestLog.day < day)))
        for q in rows:
            if not self._still_open(q):
                with self.db.session() as s:
                    s.get(QuestLog, q.id).status = "expired"

    # ----- what a person gets -----------------------------------------------------------------

    def yesterday(self, who: Principal, member: TeamMember, at: datetime) -> dict[str, int]:
        today = local(member, at).date()
        start, end = _utc(today - timedelta(days=1), "00:00", member.timezone), _utc(today, "00:00", member.timezone)
        with self.db.session() as s:
            done = s.execute(select(func.count(), func.coalesce(func.sum(QuestLog.points), 0)).where(
                QuestLog.principal_id == who.id, QuestLog.status == "done", QuestLog.done_at >= start, QuestLog.done_at < end)).one()
            approved = s.scalar(select(func.count()).select_from(Approval).where(
                Approval.approver == who.id, Approval.decision == "approve", Approval.created_at >= start, Approval.created_at < end)) or 0
            resolved = s.scalar(select(func.count()).select_from(Case).where(
                Case.org_id == self.config.organization_id, Case.resolved_at >= start, Case.resolved_at < end,
                Case.assignee == who.id)) or 0
            days = set(s.scalars(select(QuestLog.day).where(QuestLog.principal_id == who.id, QuestLog.status == "done")))
        streak, d = 0, today - timedelta(days=1)
        while d > today - timedelta(days=60):  # days off don't break a streak; a working day without a quest done does
            if d.isoformat() in days:
                streak += 1
            elif d.weekday() in member.work_days:
                break
            d -= timedelta(days=1)
        return {"quests": done[0], "points": int(done[1]), "approved": approved, "resolved": resolved, "streak": streak}

    def briefing(self, bot: ChatBot, member: TeamMember, who: Principal, at: datetime) -> tuple[str, list[Row]]:
        day = local(member, at).date().isoformat()
        self._close_finished(who, day)
        quests = self.quests(who, at, member)
        logged = self._log_quests(who, day, quests)
        y = self.yesterday(who, member, at)
        lines = [f"**Good {'morning' if local(member, at).hour < 12 else 'day'}, {who.display_name}.** Your briefing for {day}:",
                 f"Yesterday: {y['quests']} quests done" + (f" ({y['points']} points)" if y["points"] else "")
                 + f", {y['approved']} drafts approved, {y['resolved']} of your cases resolved. "
                 f"Streak: {y['streak']} day{'s' if y['streak'] != 1 else ''}."]
        rows = []
        open_quests = [(q, logged[q.key]) for q in quests if q.key in logged and logged[q.key].status == "open"]
        if open_quests:
            offer = sum(q.points for q, _ in open_quests)
            lines.append("Today's quests" + (f" ({offer} points on offer)" if offer else "") + ":")
            for q, row in open_quests:
                buttons = [Button("Open", "athena_quest_open", row.id, url=q.url)] if q.url else []
                if q.draft_value:
                    # Pinned to the revision the briefing names: a draft changed since then isn't approved unseen.
                    buttons.append(Button("Approve", "athena_quest_approve", f"{row.id}:{q.draft_value}", style="primary"))
                buttons += [Button("Snooze", "athena_quest_snooze", row.id), Button("Done", "athena_quest_done", row.id)]
                pts = f" · **{q.points} pts**" if q.points else ""
                rows.append(Row(bot.markup(f"• {bot.escape(private(q.title))}{pts}"), buttons))
        else:
            lines.append("No quests waiting for you right now. I'll nudge you if something comes up.")
        if held := self._held_tickets(who):  # issue #180: no quest or card for these, one line here and the day's notice
            tickets = "1 brought-in ticket has a draft" if held == 1 else f"{held} brought-in tickets have drafts"
            lines.append(f"{tickets} waiting for approval: {self.config.web.public_url.rstrip('/')}/approvals?all=1")
        if self.config.feature("owner_sla"):  # round 10: the queue on their inboxes, and what the limits held back
            from . import owner_sla

            block = owner_sla.shift_block(self.athena, who, at, take_held=True)
            if words := owner_sla.shift_words(block):
                lines.append(words)
            for item in block["held"][:10]:
                link = f" {item['url']}" if item.get("url") else ""
                rows.append(Row(bot.markup(f"• {bot.escape(item['text'])}{link}"), []))
        return bot.markup("\n".join(lines)), rows

    def _held_tickets(self, who: Principal) -> int:
        """How many brought-in tickets this person may see have a draft they may approve whose card is held (issue #180)."""
        with self.db.session() as s:
            drafts = list(s.scalars(_drafts_in(scope_for(who), select(Draft).where(
                Draft.status == "pending", Draft.required_level <= who.max_level, Draft.case_id.is_not(None)))))
        return len({d.case_id for d in drafts if self.athena.dispatcher.card_held(d)})

    def handoff(self, member: TeamMember, who: Principal, at: datetime) -> str:
        org, policy = self.config.organization_id, self.config.policy
        horizon = at + timedelta(hours=18)
        scope = scope_for(who)  # the counts cover only what this person may see
        with self.db.session() as s:
            waiting = s.scalar(scope.filter_cases(select(func.count()).select_from(Case).where(
                Case.org_id == org, Case.status == "awaiting_customer"))) or 0
            risky = s.scalars(scope.filter_cases(select(Case).where(
                Case.org_id == org, Case.kind == "customer", Case.status.in_(OPEN_STATUSES), Case.first_response_at.is_(None),
                Case.created_at <= at - timedelta(minutes=policy.first_response_minutes / 2)))).all()
            at_risk = sum(1 for c in risky if not brought_in_quiet(c))  # issue #180: a quiet brought-in ticket is not at risk
            pending = s.scalar(_drafts_in(scope, select(func.count()).select_from(Draft).where(
                Draft.status == "pending", Draft.required_level <= who.max_level))) or 0
            jobs = select(ScheduledJob.due_at).where(
                ScheduledJob.status == "pending", ScheduledJob.kind.in_(("reminder", "followup_1", "followup_2")),
                ScheduledJob.due_at <= horizon)
            if not scope.everything:
                jobs = jobs.where(or_(ScheduledJob.case_id.is_(None), ScheduledJob.case_id.in_(scope.filter_cases(select(Case.id)))))
            due = list(s.scalars(jobs.order_by(ScheduledJob.due_at)))
        promised = f"{len(due)} promised update{'s' if len(due) != 1 else ''} due"
        if due:
            promised += f" (first at {local(member, due[0]):%H:%M})"
        return (f"**Handoff from {who.display_name}:** {waiting} case{'s' if waiting != 1 else ''} waiting on customers, "
                f"{at_risk} SLA at risk, {pending} approval{'s' if pending != 1 else ''} pending, {promised}.\n"
                "Until the next person starts, Athena keeps triaging, drafting and watching SLAs. Customer replies wait for a reviewer.")

    def nudges(self, member: TeamMember, who: Principal, at: datetime) -> list[tuple[str, str, dict[str, Any] | None]]:
        """(dedupe key, text, draft) for things worth a ping now: new approvals they can make, and SLA risk on their cases."""
        out: list[tuple[str, str, dict[str, Any] | None]] = []
        since = member.opted_in_at or at
        scope = scope_for(who)
        with self.db.session() as s:
            drafts = list(s.scalars(_drafts_in(scope, select(Draft).where(Draft.status == "pending", Draft.required_level <= who.max_level,
                                                                          Draft.created_at >= since)).order_by(Draft.created_at)))
            mine = self._mine(who)
            risky = list(s.scalars(scope.filter_cases(select(Case).where(
                Case.org_id == self.config.organization_id, Case.kind == "customer", Case.status.in_(OPEN_STATUSES),
                Case.first_response_at.is_(None), Case.created_at <= at - timedelta(minutes=self.config.policy.first_response_minutes / 2),
                mine))))
        for d in drafts:
            if self.athena.dispatcher.card_held(d):
                continue  # issue #180: a brought-in ticket's draft gets no card anywhere; the day's one notice counts it
            described = self.athena.dispatcher.describe(d)
            out.append((f"approval:{d.id}", ChatBot.headline(described), described))
        if self.config.feature("owner_sla"):
            return out  # round 10: SLA nudges come from owner_sla.py, one person at a time
        for c in risky:
            if brought_in_quiet(c):
                continue  # issue #180: the customer waits from before the bring-in, and a person answers that wait
            out.append((f"sla:{c.id}", f"SLA risk: {c.id} \"{c.title[:80]}\" still has no first response.", None))
        return out

    # ----- the scheduler ----------------------------------------------------------------------

    async def tick(self, at: datetime | None = None) -> dict[str, int]:
        """Called from the proactive loop. Dedupes through kv, like the supervisor, so a restart never repeats a DM."""
        at = at or now()
        stats = {"briefings": 0, "nudges": 0, "handoffs": 0}
        for member in self.members():
            if not member.opted_in_at or not member.principal_id or paused(member, at):
                continue
            bot = self.athena.connectors.get(member.connector)
            who = self.athena.identity.get(member.principal_id)
            if not isinstance(bot, ChatBot) or who is None or not member.dm_channel:
                continue
            try:
                stats_for = await self._tick_member(bot, member, who, at)
            except Exception:
                log.exception("team tick for %s failed", member.id)
                continue
            for k, v in stats_for.items():
                stats[k] += v
        return stats

    async def _tick_member(self, bot: ChatBot, member: TeamMember, who: Principal, at: datetime) -> dict[str, int]:
        out = {"briefings": 0, "nudges": 0, "handoffs": 0}
        t = local(member, at)
        day = t.date().isoformat()
        minute = t.hour * 60 + t.minute
        ranges = day_ranges(member, t.weekday())  # today's ranges (a split shift has several; one may run past midnight)
        workday = bool(ranges)
        start, end = (ranges[0][0], max(e for _, e in ranges)) if ranges else (0, 0)
        brief_at = max(_minutes(member.briefing_time), start)
        if workday and brief_at <= minute < end and self.db.kv_get("team_briefing", member.id) != day:
            self.db.kv_set("team_briefing", member.id, day)
            text, rows = self.briefing(bot, member, who, at)
            await bot.post(member.dm_channel, text, rows=rows)
            out["briefings"] += 1
        working = any(s <= minute < e for s, e in overnight_tail(member, t.weekday()) + ranges)
        if working and member.notify_level != "briefing" and not self._in_meeting(member, at):
            out["nudges"] += await self._nudge(bot, member, who, at)
        # the handoff note comes after the day's last range; a night shift's comes the next morning
        tail = overnight_tail(member, t.weekday())
        ends = [(end, day)] if workday and end <= 1440 else []
        if tail:
            ends.append((max(e for _, e in tail), (t.date() - timedelta(days=1)).isoformat()))
        due = next((d for e, d in ends if e <= minute < e + HANDOFF_GRACE.total_seconds() / 60), None)
        if due is not None and self.db.kv_get("team_handoff", member.id) != due:
            self.db.kv_set("team_handoff", member.id, due)
            note = bot.markup(bot.escape(self.handoff(member, who, at)))
            await bot.post(member.dm_channel, note)
            if self.config.team.handoff_to_channel:
                await bot.post(bot.route(None, "handoff"), note)
            out["handoffs"] += 1
        return out

    def _in_meeting(self, member: TeamMember, at: datetime) -> bool:
        """In a meeting on their calendar, with meetings treated as blocked (calendar.py): nudges wait until it ends."""
        from .calendar import busy

        try:
            return busy(self.athena, member.principal_id, at)
        except Exception:  # a calendar problem must never stop the briefing and nudges
            log.exception("calendar check for %s failed", member.id)
            return False

    async def _nudge(self, bot: ChatBot, member: TeamMember, who: Principal, at: datetime) -> int:
        cutoff = (at - timedelta(hours=1)).isoformat()
        recent = [t for t in self.db.kv_get("team_nudge_times", member.id, []) if t >= cutoff]
        sent = 0
        for key, text, draft in self.nudges(member, who, at):
            if len(recent) >= self.config.team.nudges_per_hour:
                break  # the rest waits for the next hour, the briefing, or the handoff
            if self.db.kv_get("team_nudged", f"{member.id}:{key}"):
                continue
            self.db.kv_set("team_nudged", f"{member.id}:{key}", at.isoformat())
            await bot.post(member.dm_channel, bot.markup(bot.escape(text)), draft=draft)
            recent.append(at.isoformat())
            sent += 1
        self.db.kv_set("team_nudge_times", member.id, recent)
        return sent


def _drafts_in(scope: Scope, stmt: Any) -> Any:
    """Drafts on cases this person may see (PRD R18), and drafts on no case."""
    if scope.everything:
        return stmt
    return stmt.where(or_(Draft.case_id.is_(None), Draft.case_id.in_(scope.filter_cases(select(Case.id)))))
