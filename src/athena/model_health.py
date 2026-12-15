"""Is the team's AI working right now, and whose own AI works (issue #84).

`brain.available` only says a model is configured and its program or key is there. A Claude Code sign-in that stopped
working still looks available, so for seven hours every run failed while `/healthz` and the console said all was well.

- Every run on a team model (Brain.run, and the claim check on the team's checker) notes here whether it could reach
  the model: the first "can't reach it" (BrainUnavailable) starts an outage, and the next run that works ends it.
- team_model() puts that together with the tick's own marker (runtime.brain_down) and the configuration: one answer
  for `/healthz`, the Overview and Inbox callouts, and Settings → Health.
- owners() says, per person who works cases, whether their own AI can run background drafts and claim checks now
  (Background mode "Each owner's own AI", `verification.checker: owner_ai`). Names stay on the signed-in Health page;
  the public `/healthz` gets counts only.
"""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from .db import now
from .redact import forget_known

if TYPE_CHECKING:
    from .runtime import Athena

NS = "health"
RUNS_KEY = "team_runs"  # {provider.describe(): {"since", "last", "reason"}} while that team model's runs can't reach it
# A failure nobody has repeated for this long no longer counts: the model may have been fixed while nothing ran on it
# (Background mode "Each owner's own AI", a restart after a new sign-in), and health must not stay red for good.
STALE_AFTER = timedelta(hours=1)

# Why a team model can't run, as a short code: the same few words for /healthz, Health and the claim-check badge.
WORDS = {
    "not_signed_in": "the team model isn't signed in",
    "not_installed": "the team model's program isn't installed on the server",
    "out_of_credits": "the team model is out of credits",
    "no_model": "no team model is set",
    "unreachable": "the team model can't be reached",
}

OWNER_WORDS = {
    "ready": "Works",
    "failing": "Its sign-in stopped working",
    "not_connected": "No own AI connected",
    "switched_off": "Background use turned off",
    "over_cap": "Reached today's limit",
}


def reason_code(error: str | None) -> str:
    """A provider's error in one of WORDS' codes. Reads the providers' own messages (providers/*.py)."""
    low = str(error or "").lower()
    if "not signed in" in low or "not logged in" in low or "setup-token" in low or "credentials were rejected" in low \
            or "rejected the api key" in low or "no claude credentials" in low or "unauthorized" in low or "401" in low:
        return "not_signed_in"
    if "out of credits" in low:
        return "out_of_credits"
    if "isn't installed" in low or "not found; install" in low:
        return "not_installed"
    if "no model is set" in low or "supervisor only" in low:
        return "no_model"
    return "unreachable"


def note_run(db: Any, model: str, error: str | None) -> None:
    """A run on the team model `model` (provider.describe()) reached it (`error=None`) or couldn't (BrainUnavailable's
    words). Writes only when that changes something, so a working model costs one read per run."""
    runs = db.kv_get(NS, RUNS_KEY) or {}
    if error is None:
        if model in runs:
            db.kv_set(NS, RUNS_KEY, {k: v for k, v in runs.items() if k != model})
        return
    stamp = now().isoformat() + "Z"
    since = (runs.get(model) or {}).get("since") or stamp
    db.kv_set(NS, RUNS_KEY, {**runs, model: {"since": since, "last": stamp, "reason": forget_known(str(error))[:300]}})


def _fresh(entry: Any) -> bool:
    """A failure entry still counts: it has a start, and its last failure (or its start, for older entries) is recent."""
    if not isinstance(entry, dict) or not entry.get("since"):
        return False
    try:
        last = datetime.fromisoformat(str(entry.get("last") or entry["since"]).removesuffix("Z"))
    except ValueError:
        return True
    return now() - last < STALE_AFTER


def team_model(athena: Athena) -> dict[str, Any]:
    """{model, available, reason, code, words, since}: whether the team's default model can work now, and if not,
    why (`reason` in the provider's words for signed-in pages, `words` from WORDS for anyone) and since when."""
    brain = athena.brain
    model = brain.describe()
    failing = (athena.db.kv_get(NS, RUNS_KEY) or {}).get(model)
    down = athena.db.kv_get(NS, "brain_down")  # the tick found it unreachable (runtime.brain_down)
    found = failing if _fresh(failing) else (down if isinstance(down, dict) and down.get("since") else None)
    reason, since = None, (found or {}).get("since")
    if not brain.available:  # the provider's own cool-down after a failed run, or nothing configured
        reason = brain.provider.unavailable_reason or "no model access"
    elif found:
        reason = str(found.get("reason") or "no reason given")
    if reason is None:
        return {"model": model, "available": True, "reason": None, "code": None, "words": None, "since": None}
    code = reason_code(reason)
    return {"model": model, "available": False, "reason": reason, "code": code, "words": WORDS[code], "since": since}


def jev(athena: Athena, *, public: bool = False) -> dict[str, Any]:
    """Jev (features.jev) for /healthz and Settings → Health: whether it can be asked and whether the last call reached
    it. `public`: only fixed words, as /healthz may say to anyone."""
    status = athena.jev.status()
    if not public:
        return status
    words = None
    if status["enabled"] and status["reachable"] is False:
        words = "Jev can't be reached" if status["since"] else "Jev can't be asked (key or budget)"
    return {"enabled": status["enabled"], "reachable": status["reachable"], "words": words, "since": status["since"]}


def owners_in_use(athena: Athena) -> bool:
    """Whether anything runs on owners' own AI: Background mode "Each owner's own AI", or claim checks on it."""
    owners_mode = athena.background is not None and athena.background.settings().mode == "owner_ai"
    return owners_mode or athena.config.verification.checker == "owner_ai"


def owners(athena: Athena) -> list[dict[str, Any]]:
    """Each person who works cases, and whether their own AI can draft or check for them now:
    {id, name, state (an OWNER_WORDS key), words, provider, detail}. For signed-in pages only: it names people."""
    from . import ai_connections, permissions

    out = []
    for who in athena.identity.all():
        if permissions.lacks(who, "work_cases"):
            continue
        block = ai_connections.background_block(athena, who.id)
        provider = ai_connections.preferred(athena, who.id)
        row = ai_connections.get(athena.db, who.id, provider) if provider else None
        detail = ""
        if block in ("owner_paused",) or (block is None and row is not None and row.status == "problem"):
            state = "failing"
            paused = ai_connections.background_paused(athena, who.id) or {}
            detail = str(paused.get("why") or (row.detail if row is not None else "") or "")[:300]
        else:
            state = {None: "ready", "owner_has_no_ai": "not_connected", "owner_switched_off": "switched_off",
                     "over_cap": "over_cap"}.get(block, "failing")
        out.append({"id": who.id, "name": who.display_name or who.id, "state": state, "words": OWNER_WORDS[state],
                    "provider": ai_connections.PERSONAL_LABELS.get(provider or "", ""), "detail": detail})
    return out


def owner_counts(people: list[dict[str, Any]]) -> dict[str, int]:
    """How many owners are in each state: what the public /healthz may say, without names."""
    counts = Counter(p["state"] for p in people)
    return {state: counts.get(state, 0) for state in OWNER_WORDS}


def callout(athena: Athena) -> dict[str, str] | None:
    """The Overview and Inbox warning while the team's model can't work, or None. In Background mode "Each owner's
    own AI" drafts still run on owners' AI, so it says that rather than "cases wait for people"."""
    team = team_model(athena)
    if team["available"]:
        return None
    from .health import _when, time_words

    when = _when(team["since"])
    since = f" since {time_words(when, now())}" if when else ""
    owners_mode = athena.background is not None and athena.background.settings().mode == "owner_ai"
    if owners_mode:
        return {"title": "The team's AI is down",
                "text": f"{team['words'][0].upper()}{team['words'][1:]}{since}. Background drafts still run on each owner's own AI; "
                        "Settings → Health shows whose works. Anything that needs the team's AI waits."}
    return {"title": "Supervisor only",
            "text": f"Athena has no model access right now: {team['words']}{since}. The supervisor keeps working (follow-ups, "
                    "reply clocks, alerts), but cases wait for people."}
