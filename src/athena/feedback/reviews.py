"""Review invites that follow Trustpilot's rules for businesses.

Every eligible customer is invited at the same point (their case closed), never selected by satisfaction or mood, with
no incentive and no hint that only good reviews are wanted, at most once per cooldown, and with an easy opt-out.
https://ca.corporate.trustpilot.com/legal/for-businesses/guidelines-for-businesses
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Any

_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b(?:positive|good|great|glowing|favou?rable|nice|happy|5[- ]?stars?|five[- ]?stars?)\s+(?:review|rating|feedback|words?)\b", re.I),
     "asks for a positive review"),
    (re.compile(r"\bif (?:you(?:'re| are| were)|you've been|you have been) (?:happy|satisfied|pleased|delighted|enjoying)\b", re.I),
     "invites only satisfied customers"),
    (re.compile(r"\b(?:rate|give) us (?:a )?(?:5|five)\b|\b(?:5|five)[- ]stars?\b", re.I), "asks for a particular rating"),
    (re.compile(r"\b(?:discounts?|coupons?|vouchers?|gift ?cards?|gifts?|rewards?|prizes?|giveaways?|raffles?|sweepstakes|cashback"
                r"|incentives?|in exchange|free (?:month|upgrade|credit|trial|plan|licen[cs]e)|credits?)\b", re.I),
     "offers an incentive"),
)
REQUIRED_PLACEHOLDERS = ("{invite_url}", "{opt_out_url}")
STOP_WORDS = re.compile(r"(?:stop|unsubscribe|opt[ -]?out|no more(?: review)?(?: requests| emails)?|remove me)[\s.!]*", re.I)


def lint_invite(text: str, *, rendered: bool = False) -> list[str]:
    """What makes an invite non-compliant. A template must also carry the review and opt-out links."""
    problems = [why for pattern, why in _RULES if pattern.search(text or "")]
    if not rendered:
        problems += [f"it must contain {p}" for p in REQUIRED_PLACEHOLDERS if p not in (text or "")]
    return problems


def eligibility(*, customer: Any | None, product_enabled: bool, invite_url: str, can_deliver: bool,
                last_invited_at: datetime | None, at: datetime, cooldown_days: int) -> str | None:
    """None when the customer gets an invite, else the reason they don't.

    Deliberately takes no satisfaction score, sentiment or flag: selecting who to invite by those is what Trustpilot
    forbids. Keep it that way.
    """
    if customer is None:
        return "the case has no customer"
    if (customer.meta or {}).get("review_opt_out"):
        return "the customer opted out of review requests"
    if not product_enabled:
        return "review invites are off for this product"
    if not invite_url:
        return "no review link is configured (feedback.reviews.invite_url or the product's invite_url)"
    if not can_deliver:
        return "the case's channel can't send messages"
    if last_invited_at is not None and last_invited_at > at - timedelta(days=cooldown_days):
        return f"the customer was invited on {last_invited_at:%Y-%m-%d}, within {cooldown_days} days"
    return None


def is_stop(body: str) -> bool:
    """A short reply asking for no more review requests ("stop", "unsubscribe", "opt out")."""
    lines = [ln.strip() for ln in (body or "").strip().splitlines() if ln.strip()]
    return bool(lines) and len(lines[0]) <= 40 and STOP_WORDS.fullmatch(lines[0]) is not None
