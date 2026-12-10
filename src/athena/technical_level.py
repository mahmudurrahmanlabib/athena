"""A customer's technical level (issue #61): beginner, intermediate or expert, set by a person, so replies match the
reader. A developer gets the exact setting or command; a site owner gets plain numbered steps.

Behind `features.customer_technical_level` (off). The level lives in `customer.meta["technical_level"]` and reaches the
model through the case snapshot; the customer-care hat says how to write for each level (skills/customer-technical-level.md).

Only a person sets, clears, confirms or dismisses it (Admin, Lead or Engineer: whoever works cases, never a Viewer).
The model can only suggest one with `suggest_technical_level`; the suggestion waits in
`customer.meta["technical_level_suggestion"]` until a person confirms or dismisses it, and is never shown to the model.
Every change is audited.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

from .db import Case, Customer, now
from .policy import Level
from .tooling import Tool, ToolContext, schema

if TYPE_CHECKING:
    from .runtime import Athena

FEATURE = "customer_technical_level"
LEVELS = ("beginner", "intermediate", "expert")
LABELS = {"beginner": "Beginner", "intermediate": "Intermediate", "expert": "Expert"}
KEY = "technical_level"
SUGGESTION = "technical_level_suggestion"
TOOL = "suggest_technical_level"
# The model's reason is shown to people on the case page: one short line, nothing that could pass for markup or a prompt.
REASON_MAX = 200
# A helpdesk form can ask the customer (issue #87): FlyWP's dashboard sends "Technical Experience: I am not technical"
# in an internal note. A product names its own field in its settings (`technical_level_label`).
FORM_LABEL = "Technical Experience"
STATED = "stated_technical_level"  # case.meta: the customer's answer on the form, as they chose it
_FORM_WORDS = (  # first match wins: "not technical" before "technical"
    ("beginner", ("not technical", "not very technical", "not that technical", "non-technical", "non technical", "no technical",
                  "beginner", "not a developer", "non-developer", "non developer")),
    ("expert", ("developer", "expert", "very technical", "advanced", "engineer")),
    ("intermediate", ("somewhat", "some technical", "a little", "a bit", "intermediate", "fairly technical", "technical")),
)


class LevelError(ValueError):
    """A request that can't be done as asked, in words for the person or the model; `status` is the API's answer."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def enabled(athena: Athena) -> bool:
    return athena.config.feature(FEATURE)


def valid(level: Any) -> str | None:
    """The level if it is one of the three, else None. Anything read back from meta goes through this before use."""
    return level if isinstance(level, str) and level in LEVELS else None


def short_reason(text: Any) -> str:
    """The model's reason as one plain line of at most REASON_MAX characters (it is untrusted text)."""
    line = re.sub(r"[\x00-\x1f\x7f]+", " ", str(text or ""))
    line = re.sub(r"\s+", " ", line).strip()
    return line[:REASON_MAX]


def for_model(meta: dict[str, Any] | None, *, on: bool) -> dict[str, Any]:
    """customer.meta as the model sees it: never the pending suggestion; the level only while the feature is on, and only
    one of the three values."""
    shown = {k: v for k, v in (meta or {}).items() if k not in (KEY, SUGGESTION)}
    level = valid((meta or {}).get(KEY))
    if on and level:
        shown[KEY] = level
    return shown


def stated_on_form(text: str, label: str | None = None) -> str | None:
    """The customer's answer to the form's technical level field (`label: answer` on a line of a note), as one plain
    line, or None when the note has no such field."""
    name = (label or "").strip() or FORM_LABEL
    found = re.search(rf"^[ \t]*{re.escape(name)}[ \t]*:[ \t]*(.+)$", text or "", re.I | re.M)
    return short_reason(found.group(1)) or None if found else None


def level_from_form(answer: str | None) -> str | None:
    """One of the three levels for a form's answer ("I am not technical" is a beginner), or None when it isn't clear."""
    words = (answer or "").lower().replace("’", "'")
    level = next((level for level, keys in _FORM_WORDS if any(k in words for k in keys)), None)
    # "Not an expert" or "I'm no developer" must never read as an expert: a negated answer isn't clear enough.
    if level == "expert" and re.search(r"\b(not|no|non|never)\b|n't", words):
        return None
    return level


def suggest_from_form(customer: Customer, answer: str, *, actor: str, case_id: str | None) -> str | None:
    """The form's answer as a suggestion for a person to confirm (session-bound `customer`). Nothing when a person set a
    level already, a suggestion waits, or the answer doesn't name a level. Returns the level suggested; the caller
    audits it."""
    level = level_from_form(answer)
    meta = dict(customer.meta or {})
    if level is None or valid(meta.get(KEY)) or isinstance(meta.get(SUGGESTION), dict):
        return None
    meta[SUGGESTION] = {"level": level, "reason": short_reason(f"The customer chose on the form: {answer}"),
                        "case_id": case_id, "by": actor, "at": now().isoformat(timespec="seconds")}
    customer.meta = meta
    return level


def view(customer: Customer | None) -> dict[str, Any]:
    """What a person sees: the level and any pending suggestion."""
    meta = (customer.meta if customer else None) or {}
    level = valid(meta.get(KEY))
    raw = meta.get(SUGGESTION) if isinstance(meta.get(SUGGESTION), dict) else {}
    suggested = valid(raw.get("level"))
    suggestion = ({"level": suggested, "label": LABELS[suggested], "reason": short_reason(raw.get("reason")),
                   "case_id": raw.get("case_id"), "at": raw.get("at")} if suggested else None)
    return {"customer_id": customer.id if customer else None, "level": level, "label": LABELS.get(level or "", ""),
            "suggestion": suggestion, "levels": list(LEVELS)}


def _customer(s: Any, athena: Athena, customer_id: str) -> Customer:
    customer = s.get(Customer, customer_id)
    if customer is None or customer.org_id != athena.config.organization_id:
        raise LevelError("unknown customer", 404)
    return customer


def set_level(athena: Athena, customer_id: str, level: str | None, *, actor: str, case_id: str | None = None) -> dict[str, Any]:
    """A person sets the level, or clears it with None. A pending suggestion is settled by it (removed)."""
    if level is not None and valid(level) is None:
        raise LevelError(f"level must be one of {', '.join(LEVELS)}, or empty to clear it")
    with athena.db.session() as s:
        customer = _customer(s, athena, customer_id)
        meta = dict(customer.meta or {})
        before = valid(meta.get(KEY))
        had_suggestion = SUGGESTION in meta
        meta.pop(SUGGESTION, None)
        if level is None:
            meta.pop(KEY, None)
        else:
            meta[KEY] = level
        customer.meta = meta
        shown = view(customer)
    athena.db.audit(athena.config.organization_id, actor, "customer.technical_level_set" if level else "customer.technical_level_cleared",
                    case_id, customer_id=customer_id, level=level, before=before, suggestion_settled=had_suggestion)
    return shown


def suggest(athena: Athena, customer_id: str, level: str, reason: str, *, actor: str, case_id: str | None) -> str:
    """The model's suggestion. It changes nothing a reply depends on until a person confirms it."""
    if valid(level) is None:
        raise LevelError(f"level must be one of {', '.join(LEVELS)}")
    reason = short_reason(reason)
    if not reason:
        raise LevelError("say briefly why, from what the customer wrote, for the person who confirms it")
    with athena.db.session() as s:
        customer = _customer(s, athena, customer_id)
        meta = dict(customer.meta or {})
        if valid(meta.get(KEY)) == level:
            return f"The customer's technical level is already {level}; nothing to suggest."
        pending = meta.get(SUGGESTION) if isinstance(meta.get(SUGGESTION), dict) else {}
        if valid(pending.get("level")) == level:
            return f"{level} is already suggested and waits for a person."
        meta[SUGGESTION] = {"level": level, "reason": reason, "case_id": case_id, "by": actor, "at": now().isoformat(timespec="seconds")}
        customer.meta = meta
    athena.db.audit(athena.config.organization_id, actor, "customer.technical_level_suggested", case_id,
                    customer_id=customer_id, level=level, reason=reason)
    return (f"Suggested {level}. A person confirms or dismisses it; until then write for the level the case shows "
            f"(or none).")


def settle(athena: Athena, customer_id: str, *, confirm: bool, actor: str, expected: str | None = None,
           case_id: str | None = None) -> dict[str, Any]:
    """A person confirms (applies) or dismisses the pending suggestion. `expected` is the level they saw: when the
    suggestion changed since, nothing happens."""
    with athena.db.session() as s:
        customer = _customer(s, athena, customer_id)
        meta = dict(customer.meta or {})
        pending = meta.get(SUGGESTION) if isinstance(meta.get(SUGGESTION), dict) else {}
        level = valid(pending.get("level"))
        if level is None:
            raise LevelError("there is no suggestion waiting", 409)
        if expected is not None and expected != level:
            raise LevelError(f"the suggestion changed to {level}; look again before confirming", 409)
        before = valid(meta.get(KEY))
        meta.pop(SUGGESTION, None)
        if confirm:
            meta[KEY] = level
        customer.meta = meta
        shown = view(customer)
    athena.db.audit(athena.config.organization_id, actor,
                    "customer.technical_level_confirmed" if confirm else "customer.technical_level_dismissed",
                    case_id or pending.get("case_id"), customer_id=customer_id, level=level, before=before,
                    suggested_by=pending.get("by"))
    return shown


def tools(athena: Athena) -> list[Tool]:
    """The model's one tool, only while the feature is on. It writes the suggestion and nothing else."""
    if not enabled(athena):
        return []

    async def suggest_technical_level(i: dict[str, Any], ctx: ToolContext) -> Any:
        case_id = str(i.get("case_id") or "")
        with athena.db.session() as s:
            case = s.get(Case, case_id)
            if case is None or case.org_id != athena.config.organization_id:
                raise LevelError(f"unknown case {case_id}")
            if not case.customer_id:
                raise LevelError("this case has no customer")
            customer_id = case.customer_id
        return suggest(athena, customer_id, str(i.get("level") or ""), str(i.get("reason") or ""), actor=ctx.actor, case_id=case_id)

    S = {"type": "string"}
    return [Tool(
        TOOL,
        "Suggest the case customer's technical level, for a person to confirm: beginner (a site owner who needs plain "
        "steps), intermediate (comfortable with settings and dashboards), expert (a developer: code, logs, CLI). Use it "
        "only on clear evidence in what the customer wrote. It changes nothing until a person confirms it.",
        schema({"case_id": S, "level": {"type": "string", "enum": list(LEVELS)},
                "reason": {"type": "string", "description": f"One short line (at most {REASON_MAX} characters) for the person who confirms it."}},
               ["case_id", "level", "reason"]),
        suggest_technical_level, Level.DIAGNOSE, "edit")]
