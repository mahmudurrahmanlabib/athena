"""What each feature that is on is still waiting for on this install (config.FEATURE_NEEDS), in plain words.

Settings → Configuration groups the flags by it, the Health page lists what is waiting, and the routines that would
find nothing to do (the feedback, docs gap and learning ticks) skip their run until it is there. Every check is a
cheap read of what Athena already has: no network, no model call.
"""

from __future__ import annotations

import time
import weakref
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from .config import FEATURE_NEEDS, FEATURES
from .db import Case, Draft, Knowledge

if TYPE_CHECKING:
    from .runtime import Athena

CACHE_SECONDS = 300  # a tick asks every minute; what a feature waits for rarely changes faster than this

# The words for one need (or one "a|b" pair) when the generic wording below isn't clear enough.
WORDS: dict[str, str] = {
    "team_ai": "the team's AI",
    "knowledge": "knowledge for at least one product",
    "sent_drafts": "a first approved reply",
    "resolved_cases": "a case resolved with evidence",
    "triaged_cases": "a case sorted into a category (an AI does this while it works the case)",
    "n8n_tool": "an n8n workflow tool",
    "jev_key": "a Jev key (jev.api_key_env, OPENROUTER_API_KEY by default, in .env)",
    "pager_ladder": "a pager ladder (pager.ladder or pager.products.<slug>.ladder)",
    "resolved_cases|knowledge": "a case resolved with evidence, or knowledge for at least one product",
    "setting:feedback.reviews.invite_url|product_setting:feedback.invite_url": "a review link (feedback.reviews.invite_url)",
    "product_setting:auto_send": "a product that allows auto-send (its auto_send setting)",
    "connector:slack|connector:mattermost": "a Slack or Mattermost bot connection",
    # The FreeScout API connector; freescout-mcp is another type and doesn't count (its open tickets can't be listed, #180).
    "connector:freescout": "a FreeScout connection through its API module (freescout-mcp doesn't count)",
    "setting:code.checkouts": "a product checkout (code.checkouts in athena.yaml)",
    "setting:routing": "named models for drafts and heavy work (routing: in athena.yaml, with both under models:)",
}
CONNECTOR_NAMES = {"crisp": "Crisp", "slack": "Slack bot", "mattermost": "Mattermost bot", "discord": "Discord bot", "marketplace": "marketplace",
                   "github": "GitHub", "freescout": "FreeScout"}

_cache: weakref.WeakKeyDictionary[Any, dict[str, tuple[float, bool]]] = weakref.WeakKeyDictionary()


def words(need: str) -> str:
    """One need as a person would say it."""
    if need in WORDS:
        return WORDS[need]
    if "|" in need:
        return " or ".join(words(n) for n in need.split("|"))
    kind, _, arg = need.partition(":")
    if kind == "connector":
        return f"a {CONNECTOR_NAMES.get(arg, arg)} connection"
    if kind == "setting":
        return f"the setting {arg}"
    if kind == "product_setting":
        return f"a product with {arg} in its settings"
    if kind == "feature":
        return f"{arg.replace('_', ' ')} turned on (features.{arg})"
    raise ValueError(f"unknown need '{need}'")


def met(athena: Athena, need: str) -> bool:
    """Whether this install has what one need asks for. An unknown need raises, so a typo in FEATURE_NEEDS fails loudly."""
    if "|" in need:
        return any(met(athena, n) for n in need.split("|"))
    org = athena.config.organization_id
    kind, _, arg = need.partition(":")
    if kind == "team_ai":
        return bool(athena.brain.available)
    if kind == "connector":
        return any(c.type == arg for c in athena.connectors.all())
    if kind == "setting":
        return _filled(_walk(athena.config, arg))
    if kind == "product_setting":
        return any(_filled(_walk(p.settings or {}, arg)) for p in athena.products.all())
    if kind == "feature":
        return athena.config.feature(arg)
    queries = {
        "knowledge": select(Knowledge.id).where(Knowledge.org_id == org, Knowledge.product_id.is_not(None),
                                                Knowledge.status.in_(("verified", "proposed"))),
        "sent_drafts": select(Draft.id).where(Draft.status == "sent"),
        "resolved_cases": select(Case.id).where(Case.org_id == org, Case.kind == "customer", Case.resolved_at.is_not(None)),
        "triaged_cases": select(Case.id).where(Case.org_id == org, Case.kind == "customer", Case.category.is_not(None),
                                               Case.category != ""),
    }
    if kind == "jev_key" and not arg:
        return athena.jev.api_key() is not None
    if kind == "pager_ladder" and not arg:
        pager = athena.config.pager
        return bool(pager.ladder) or any(p.ladder for p in pager.products.values())
    if kind == "n8n_tool" and not arg:
        # Off with the flag; a tool under an old N8N_ key name is turned on but never offered.
        return athena.n8n.enabled and bool(athena.n8n.offered())
    if kind not in queries or arg:
        raise ValueError(f"unknown need '{need}'")
    with athena.db.session() as s:
        return s.scalars(queries[kind].limit(1)).first() is not None


def waiting_for(athena: Athena, name: str) -> list[str]:
    """What one feature still needs here, in words; [] when it has everything (whether or not it is on)."""
    return [words(n) for n in FEATURE_NEEDS.get(name, ()) if not met(athena, n)]


def readiness(athena: Athena) -> dict[str, dict[str, Any]]:
    """For every feature that is on: {"ready": bool, "waiting_for": [plain words]}."""
    out = {}
    for name in FEATURES:
        if athena.config.feature(name):
            missing = waiting_for(athena, name)
            out[name] = {"ready": not missing, "waiting_for": missing}
    return out


def ready(athena: Athena, name: str) -> bool:
    """Whether a feature has what it needs, remembered for CACHE_SECONDS: for the ticks that ask every minute."""
    at = time.monotonic()
    seen = _cache.setdefault(athena, {})
    hit = seen.get(name)
    if hit is not None and at - hit[0] < CACHE_SECONDS:
        return hit[1]
    ok = not waiting_for(athena, name)
    seen[name] = (at, ok)
    return ok


def _walk(node: Any, path: str) -> Any:
    for part in path.split("."):
        node = node.get(part) if isinstance(node, dict) else getattr(node, part, None)
        if node is None:
            return None
    return node


def _filled(value: Any) -> bool:
    return bool(value) and value != "off"
