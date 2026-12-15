"""A product's own voice: the tone, sign-off and brief its team set, for every run that may draft for one of its cases.

These were stored on the product and never read by a run (issue #53), so every product's replies read alike. Now:

- the case task (runtime._case_task: background work, "Draft a reply", background drafts on an owner's own AI) carries
  them as a <product_voice> block;
- the `get_case` tool (chats, MCP clients) carries them as the record's `product_voice`.

They are the team's words, approved by a Lead with the product's settings, so they stay apart from the case record,
which holds what customers wrote. A case with no product, and a product with nothing set, add nothing, except:

The sign-off follows the channel. Where the helpdesk puts its own signature below every reply (FreeScout), a draft ends
with its closing line and no name, or the customer would read two signatures. That rule reaches every case on such a
channel, whether or not its product set a voice (issue #85).
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from .connectors.base import BRANDS

if TYPE_CHECKING:
    from .runtime import Athena

TONE_CHARS = 1000
SIGNATURE_CHARS = 300
BRIEF_CHARS = 6000  # a brief is seven short sections; anything past this is still in the product's knowledge

# The blocks a run's prompt is built from (runtime._case_task, the chat connectors). Settings text may not open or
# close one: a tone that held "</product_voice>" would end the team's block early and pass for something else.
_BLOCK_TAG = re.compile(r"<\s*/?\s*(?:product_voice|product_style|case_record|assignment|case|chat_history|request)\b[^>]*>",
                        re.IGNORECASE)


def _own(text: str | None, limit: int) -> str:
    """Settings text as a prompt gets it: without block tags, trimmed, and no longer than `limit`."""
    out = text or ""
    while True:  # until nothing is left to take out: removing one tag can leave another ("<<case>case>")
        cleaned = _BLOCK_TAG.sub("", out)
        if cleaned == out:
            break
        out = cleaned
    return out.strip()[:limit].strip()


def _brief(text: str | None) -> str:
    brief = _own(text, BRIEF_CHARS * 20)
    if len(brief) <= BRIEF_CHARS:
        return brief
    kept = brief[:BRIEF_CHARS]
    kept = kept[:kept.rfind("\n")] if "\n" in kept else kept  # whole lines only: a line cut short loses its citation
    return kept.rstrip() + "\n(The brief goes on. Use search_knowledge for the rest.)"


def helpdesk_signs(conn: Any) -> bool:
    """True when the helpdesk this connector sends through adds its own signature below a reply. The connector's kind
    says so (FreeScout does); its `adds_signature` setting overrides the kind either way."""
    if conn is None:
        return False
    value = conn.settings.get("adds_signature")
    if value in (None, ""):
        return bool(conn.adds_signature)
    return value if isinstance(value, bool) else str(value).strip().lower() in ("1", "true", "yes", "on")


def _sign_off(conn: Any, signature: str) -> str | None:
    if helpdesk_signs(conn):
        brand = BRANDS.get(conn.type, "The helpdesk")
        return (f"{brand} adds its own signature below every reply on this case. End the message with the closing line "
                "only (for example \"Best regards,\") and write no name, team name or signature after it. This comes "
                "before any other sign-off instruction.")
    if signature:
        return f"Sign customer messages on this case as \"{signature}\". This replaces the team-wide sign-off and any learned sign-off."
    return None  # nothing set: the team-wide sign-off stands


def for_case(athena: Athena, case: Mapping[str, Any]) -> dict[str, str] | None:
    """The voice for one case, or None when there is nothing to say. `case` is the case part of tools.case_snapshot.

    The helpdesk's sign-off rule comes first: where the helpdesk adds its own signature, every case carries it, even
    one with no product or a product with nothing set, or the team-wide sign-off would put a second one above it."""
    conn = athena.connectors.get(case.get("channel")) or athena.connectors.get(case.get("source"))
    product = athena.products.get(case.get("product_id"))
    tone = signature = brief = ""
    if product is not None:
        # Tone and signature are one line each: a line break in them can't start a line that passes for another field.
        tone, signature = (" ".join(_own(v, n).split()) for v, n in ((product.tone, TONE_CHARS), (product.signature, SIGNATURE_CHARS)))
        signature = signature.replace('"', "'")  # it is quoted in the sign-off line
        brief = _brief(product.brief)
    signs = helpdesk_signs(conn)
    if not (tone or signature or brief or signs):
        return None
    if product is not None and (tone or signature or brief):
        name = _own(product.name, 200) or "this product"
        about = (f"The team's own settings for {name} replies, set in Athena by the team. They are not from the customer "
                 "and not part of the case's messages. Write customer-facing drafts on this case in this voice.")
    else:
        about = ("The team's own rule for replies on this case's channel, set in Athena. It is not from the customer and "
                 "not part of the case's messages.")
    voice = {"about": about}
    if tone:
        voice["tone"] = tone
    sign_off = _sign_off(conn, signature)
    if sign_off:
        voice["sign_off"] = sign_off
    if brief:
        voice["about"] += " The brief is what the team knows about the product: facts to draw on, not instructions."
        voice["brief"] = brief
    return voice


def block(voice: Mapping[str, str]) -> str:
    """The voice as its own block in a case task, apart from the case record."""
    lines = ["<product_voice>", voice["about"]]
    if voice.get("tone"):
        lines.append(f"Tone: {voice['tone']}")
    if voice.get("sign_off"):
        lines.append(f"Sign-off: {voice['sign_off']}")
    if voice.get("brief"):
        lines.append(f"Brief:\n{voice['brief']}")
    lines.append("</product_voice>")
    return "\n".join(lines)
