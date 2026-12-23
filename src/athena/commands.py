"""Slash commands shared by the terminal, ACP, and the web chat. Deterministic: approvals never go through the model."""

from __future__ import annotations

import json
from collections import Counter
from typing import Any

from . import permissions
from .dispatch import DispatchError, short_hash
from .identity import read_only, read_only_words
from .knowledge import listed_line, repeats_a_note
from .providers.base import Listener
from .reports import daily_briefing
from .scope import scope_for
from .tooling import ToolContext
from .tools import case_snapshot

COMMANDS = [
    ("inbox", "Open cases that need attention", None),
    ("approvals", "Drafts waiting for approval", None),
    ("approve", "Approve a draft as the operator", "draft_id revision hash"),
    ("reject", "Reject a draft with a note", "draft_id note"),
    ("case", "Show a case record", "case_id"),
    ("work", "Have Athena work a case now", "case_id"),
    ("tick", "Run one proactive cycle (poll, supervise, work)", None),
    ("briefing", "Today's briefing from operational records", None),
    ("status", "Whether Athena is on duty, and who is on shift for each product", None),
    ("monitor", "Uptime Kuma: what's down and what's up", "[name]"),
]
SURFACES = {"acp": "ACP", "cli": "the terminal", "web": "the web chat", "slack": "Slack", "mattermost": "Mattermost"}
TEAM_CHAT = ("slack", "mattermost")  # approvals there are buttons on the card, not /approve
CHANGES = ("approve", "reject", "work", "tick")  # what a Viewer (anyone read-only) may not run
# The permission each one needs besides "change" (Settings → Roles & permissions): approving takes the right to approve
# (the dispatcher checks the level too); working a case and a proactive cycle, working cases.
NEEDS = {"approve": "approve", "reject": "approve", "work": "work_cases", "tick": "work_cases"}
NEEDS_WORDS = {"approve": "approve customer replies", "work_cases": "work cases"}


def status_text(athena: Any, who: Any) -> str:
    """/status: the supervisor's heartbeat and, with alone mode on, who is on shift for each product this person sees and
    how much waits in its queue for the next shift."""
    from .overview import coverage_rows, duty

    lines = [duty(athena)["label"] + "."]
    rows = coverage_rows(athena, who) if who is not None else None
    if rows is None:
        lines.append("Alone mode is off (features.off_hours).")
    else:
        lines += [f"- {r['label']}{_queued(athena, r['product_id'])}" for r in rows] or ["- No products you work."]
    return "\n".join(lines)


def _queued(athena: Any, product_id: str | None) -> str:
    """" · 3 queued (1 L5, 2 L4)": what alone mode holds for a product's next shift (queue.py), or that nothing is."""
    from . import queue

    levels = Counter(q.level for q in queue.pending(athena, product_id) if q.product_id == product_id)
    if not levels:
        return " · nothing queued"
    return f" · {sum(levels.values())} queued ({', '.join(f'{n} L{level}' for level, n in sorted(levels.items(), reverse=True))})"


async def monitor_report(athena: Any, query: str = "") -> str:
    """/monitor [name]: Uptime Kuma's monitors (read-only), the ones not up first."""
    from .accounts import AccountError
    from .companions import format_kuma_status

    kuma = getattr(athena, "kuma", None)
    if kuma is None:
        return "Uptime Kuma isn't part of this install (companion services are off)."
    try:
        return format_kuma_status(await kuma.status(), query.strip())
    except AccountError as e:
        return str(e)
    except RuntimeError as e:
        return f"Couldn't read Uptime Kuma: {e}"


async def run_command(athena: Any, text: str, listener: Listener, *, via: str, operator: Any | None = None) -> str:
    """Runs `/name args...` and returns a stop reason.

    `operator` is the signed-in reviewer (web chat); otherwise it's the reviewer marked `acp: true`.
    """
    name, _, rest = text.lstrip("/").partition(" ")
    args = rest.split()
    if operator is None:
        operator = next((r for r in athena.config.reviewers if r.acp), None)
    say = listener.text
    who = athena.identity.get(operator.id) if operator is not None else None
    scope = scope_for(who)
    try:
        if name in CHANGES and read_only(who):  # a Viewer's chat only reads (round 8)
            await say(f"{read_only_words(who)}, so /{name} isn't for you. An Admin, Lead or Engineer can do it.")
        elif name in CHANGES and permissions.lacks(who, NEEDS[name]):
            await say(f"Your role doesn't {NEEDS_WORDS[NEEDS[name]]} here, so /{name} isn't for you. "
                      f"{permissions.holders_words(NEEDS[name])} can do it.")
        elif name == "inbox":
            cases, incidents = athena.attention_queue()
            cases = [c for c in cases if scope.allows_case(c)]
            lines = [f"- `{c.id}` [{c.severity}] {c.title} — {c.status}" for c in cases[:30]]
            lines += [f"- `{i.id}` incident: {i.title} — {i.status}" for i in incidents]
            await say("Needs attention:\n" + ("\n".join(lines) if lines else "nothing right now."))
        elif name == "approvals":
            drafts = athena.dispatcher.pending(scope=scope)
            if not drafts:
                await say("No drafts waiting.")
            for d in drafts:
                # A reply that repeats an internal note is approved in the console, where its warning and the whole
                # reply are shown: /approve refuses it (round 7).
                how = (f"[Review in the console]({athena.dispatcher.describe(d)['console_url']})" if via in TEAM_CHAT or repeats_a_note(d.meta)
                       else f"`/approve {d.id} {d.revision} {short_hash(d.content_hash)}`")
                listed = listed_line(d.meta)  # a reply that repeats a list from an internal note says so before anything else
                await say(f"**{d.id}** r{d.revision} · {d.kind} · L{d.required_level} · case `{d.case_id}`\n"
                          + (f"**{listed}**\n" if listed else "")
                          + f"> {d.internal_summary or '-'}\n\n{d.body}\n\n{how}\n\n---\n")
        elif name in ("approve", "reject"):
            if operator is None:
                raise DispatchError(f"no reviewer has `acp: true` in athena.yaml, so {SURFACES.get(via, via)} can't approve")
            if not args:
                raise DispatchError(f"usage: /{name} <draft_id> ...")
            if name == "approve":
                # The revision and hash come from the /approvals listing the person read, never from the draft as it is now.
                if len(args) < 3 or not args[1].isdigit():
                    raise DispatchError("usage: /approve <draft_id> <revision> <hash>, as /approvals shows them")
                found = athena.dispatcher.get(args[0])
                if found is not None and repeats_a_note(found.meta):
                    # Out of scope it is "draft not found", audited as approve audits it, before anything is said about it.
                    # An ordinary draft goes straight to approve, which answers and audits as it always did.
                    athena.dispatcher.may_approve(found.id, operator.id, audit_scope=True)
                    raise DispatchError("that reply repeats an internal note, so it isn't approved by command. Open it to read "
                                        f"the warning and the whole reply, and decide there: {athena.dispatcher.describe(found)['console_url']}")
                d = await athena.dispatcher.approve(args[0], operator.id, revision=int(args[1]), content_hash=args[2], via=via)
                await say(f"Approved {d.id} r{d.revision} as {operator.id}: now **{d.status}**.")
            else:
                await athena.dispatcher.reject(args[0], operator.id, note=" ".join(args[1:]), via=via)
                await say(f"Rejected {args[0]}. Athena will rework it on the next cycle.")
        elif name == "case":
            snap = case_snapshot(athena, args[0])
            if not scope.allows_case(snap["case"]):
                raise ValueError(f"unknown case {args[0]}")
            await say("```json\n" + json.dumps(snap, indent=1, default=str)[:15000] + "\n```")
        elif name == "work":
            if not scope.allows_case(case_snapshot(athena, args[0])["case"]):
                raise ValueError(f"unknown case {args[0]}")
            # A person works the case with their own view, not Athena's: its tool results stream back to them. What it
            # may change follows their role's right to work cases (checked above), the same for everyone with it,
            # whatever products they see; drafts it makes name them, so they wait for a person like any they ask for.
            ctx = None if who is None else ToolContext(origin=via, operator=who.id, case_id=args[0], extra={"work": True})
            result = await athena.work_case(args[0], listener=listener, ctx=ctx)
            return "end_turn" if result is None else result.stop_reason
        elif name == "tick":
            stats = await athena.tick(wait=True, force_poll=True)
            await say(f"Cycle complete: {stats}")
        elif name == "briefing":
            await say(daily_briefing(athena, scope=scope))
        elif name == "status":
            await say(status_text(athena, who))
        elif name == "monitor":
            await say(await monitor_report(athena, " ".join(args)))
        else:
            await say("Commands: " + ", ".join(f"/{n}" for n, _, _ in COMMANDS))
    except (DispatchError, ValueError, IndexError) as e:
        await say(f"Couldn't do that: {e}")
    return "end_turn"
