"""Risk phrases in customer messages: refunds, cancellations, churn, legal threats, public escalation.

Plain pattern matching, so counts in reports are reproducible and every hit carries the words that triggered it.
Tone (anger, frustration) is not here: the model judges that and records it as a flag with its evidence.
"""

from __future__ import annotations

import re

PATTERNS: dict[str, tuple[str, ...]] = {
    "refund": (
        r"\brefund(?:ed|s|ing)?\b", r"\bmoney back\b", r"\bcharge ?backs?\b", r"\bdispute (?:the|this|a) (?:charge|payment)\b",
        r"\breverse (?:the|this) (?:charge|payment)\b",
    ),
    "cancel": (
        r"\bcancel(?:l?ing|l?ed|lation)?\b[^.\n]{0,30}\b(?:subscription|plan|account|licen[cs]e|order|membership|renewal)\b",
        r"\bclose my account\b", r"\bdelete my account\b", r"\bnot (?:going to )?renew(?:ing)?\b",
    ),
    "churn": (
        # "switch to" alone is everyday support talk (the Pro plan, the staging site): it needs someone leaving for another.
        r"\b(?:i(?:'m| am| will|'ll)?|we(?:'re| are| will|'ll)?) (?:thinking of |considering |going to )?switch(?:ing)? (?:over )?to "
        r"(?:a |an )?(?:different|another|competitor|other)\b",
        r"\bmov(?:e|ing) (?:over )?to (?:a |an )?(?:different|another|competitor)\b",
        r"\blooking (?:at|for) (?:an? )?alternatives?\b", r"\bgo(?:ing)? elsewhere\b", r"\bfind another (?:provider|tool|plugin|service)\b",
        r"\blast chance\b",
    ),
    "legal": (
        r"\blawyers?\b", r"\battorneys?\b", r"\blegal action\b", r"\b(?:sue|suing)\b", r"\bsmall claims\b", r"\bcourt\b",
        r"\bconsumer protection\b", r"\bfile a (?:formal )?complaint\b",
    ),
    "public": (
        # Site names alone turn up in every email signature ("Follow us on Twitter | G2 leader"): they need intent.
        r"\b(?:post|share|write|leave|review)\b[^.\n]{0,40}\b(?:twitter|x\.com|reddit|g2|capterra|product ?hunt|trustpilot)\b",
        r"\b(?:bad|negative|1[- ]star|one[- ]star) review\b", r"\b(?:post|share) (?:this|it) (?:on|to|publicly)\b",
        r"\btweet(?:ing)?\b", r"\bsocial media\b",
    ),
}
_COMPILED = {name: [re.compile(p, re.I) for p in pats] for name, pats in PATTERNS.items()}


def detect(text: str) -> dict[str, list[str]]:
    """{signal: [the matching words, with a little context]} for each signal found."""
    found: dict[str, list[str]] = {}
    for name, patterns in _COMPILED.items():
        for p in patterns:
            for m in p.finditer(text or ""):
                start, end = max(0, m.start() - 40), min(len(text), m.end() + 40)
                snippet = " ".join(text[start:end].split())
                found.setdefault(name, [])
                if snippet not in found[name]:
                    found[name].append(snippet)
    return found
