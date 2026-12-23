"""A product's own voice: the tone, sign-off, reply rules and brief its team set, for every run that may draft for one of
its cases.

These were stored on the product and never read by a run (issue #53), so every product's replies read alike. Now:

- the case task (runtime._case_task: background work, "Draft a reply", background drafts on an owner's own AI) carries
  them as a <product_voice> block;
- the `get_case` tool (chats, MCP clients) carries them as the record's `product_voice`.

They are the team's words, approved by a Lead with the product's settings, so they stay apart from the case record,
which holds what customers wrote. A case with no product, and a product with nothing set, add nothing, except:

Reply rules (issue #177) are the team's standing instructions for replies on the product: no apologies, how an update
request is worded, the closing policy. A Lead or Admin writes them directly (save_rules: the console's product page,
`athena product rules`); an onboarding proposal never changes them. Every run that may draft reads them, apart from what
search happens to find. Text inside ``` code blocks in them is wording the team approved for customers: the
internal-quote guard lets a draft on that product repeat it (knowledge.KnowledgeStore.internal_match), as long as every
block in the rules reads one way only (approved_wording). Tone and sign-off
can be saved the same direct way (save_voice), with no proposal and no notice to the team.

The sign-off follows the channel. Where the helpdesk puts its own signature below every reply (FreeScout), a draft ends
with its closing line and no name, or the customer would read two signatures. That rule reaches every case on such a
channel, whether or not its product set a voice (issue #85).
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any

from markdown_it import MarkdownIt

from .connectors.base import BRANDS
from .db import Product, now

if TYPE_CHECKING:
    from .db import Database
    from .runtime import Athena

TONE_CHARS = 1000
SIGNATURE_CHARS = 300
RULES_CHARS = 8000  # a page of rules and approved wording; a longer text belongs in knowledge
RULES_KEPT = 10  # earlier versions kept on the product, newest first, so a Lead can put one back
BRIEF_CHARS = 6000  # a brief is seven short sections; anything past this is still in the product's knowledge

# The blocks a run's prompt is built from (runtime._case_task, the chat connectors). Settings text may not open or
# close one: a tone that held "</product_voice>" would end the team's block early and pass for something else.
_BLOCK_TAG = re.compile(r"<\s*/?\s*(?:product_voice|product_style|team_rules|case_record|assignment|case|chat_history|request)\b[^>]*>",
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


def rules_of(product: Product | None) -> str:
    """A product's reply rules as a prompt gets them: without block tags, trimmed. "" when it has none."""
    return _own(product.reply_rules, RULES_CHARS) if product is not None else ""


# Approved wording is read line by line and fails closed. A fence is a line of its own: up to three spaces, exactly three
# backticks, then for an opener an info string with no backtick ("```text"), for a closer nothing but spaces. Openers
# and closers take turns. Any other line with three backticks in a row (a fence in a list item, a four-backtick fence,
# a closer with text after it, ```code``` in a sentence or inside a block) or a block left open makes the whole text
# ambiguous: then nothing in it is approved until a person fixes it (CODE_BLOCK_PROBLEM). So does ~~~ anywhere (another
# fence, which Markdown also opens inside a list item or a quote: "- ~~~", "> ~~~"), a comment (<!--), <![CDATA[, <?,
# <!DOCTYPE, and a <pre> or <code> tag or a tag whose text a browser shows raw (<script>, <textarea> ...) anywhere.
# Then the reading is checked against Markdown's own (CommonMark, as markdown-it parses it): any HTML block (a block tag
# such as <div> or <center> at the start of a line, or any whole tag alone on its line, such as <span>) or any fence
# Markdown pairs differently from Athena approves nothing. Markdown shows a fence line inside an HTML block as part of
# it, so the person reading the rules would see other blocks than Athena reads. A tag name inside a sentence ("the
# customer's <address>") opens no block; nor does a placeholder such as <preferred date> or <code_name>. One or two
# backticks are ordinary text.
_RAW_TAGS = "pre|code|script|style|textarea|xmp|plaintext|iframe|noembed|noframes|noscript"
# The tag name ends there: not <preferred date>, <code_name>, <prefix>.
_HTML_ANYWHERE = re.compile(rf"<!--|<!\[CDATA\[|<\?|<![A-Za-z]|</?(?:{_RAW_TAGS})(?=[\s/>]|$)|~~~", re.IGNORECASE)
_FENCE_OPEN = re.compile(r" {0,3}```[^`]*")
_FENCE_CLOSE = re.compile(r" {0,3}```[ \t]*")
_MARKDOWN = MarkdownIt("commonmark")
CODE_BLOCK_PROBLEM = ("A code block in these rules isn't written in a way Athena can read, so no wording in them counts as "
                      "approved for customers. Put ``` alone on the lines before and after each block (a word such as "
                      "text may follow the opening one), use three backticks nowhere else, and leave out ~~~, <!-- comments, "
                      "<pre> and <code>, and HTML tags at the start of a line or alone on one, such as <div> or <details>.")
CODE_BLOCK_SAVED = "No wording is approved yet: see the note below."  # the page shows CODE_BLOCK_PROBLEM in full


def _code_blocks(rules: str | None) -> list[str] | None:
    """The text of each ``` block in the rules, or None when the blocks can't be read for certain."""
    blocks: list[str] = []
    spans: list[tuple[int, int]] = []  # each block's opening and closing line, to check against Markdown's reading
    inside: list[str] | None = None
    text = (rules or "").replace("\r\n", "\n").replace("\r", "\n")
    if _HTML_ANYWHERE.search(text):
        return None
    for n, line in enumerate(text.split("\n")):
        if inside is None and _FENCE_OPEN.fullmatch(line):
            inside, opened = [], n
        elif inside is not None and _FENCE_CLOSE.fullmatch(line):
            blocks.append("\n".join(inside))
            spans.append((opened, n + 1))
            inside = None
        elif "```" in line:
            return None
        elif inside is not None:
            inside.append(line)
    if inside is not None:
        return None
    tokens = _MARKDOWN.parse(text)
    if any(t.type == "html_block" for t in tokens):
        return None
    fences = [(t.map[0], t.map[1]) for t in tokens if t.type == "fence" and t.map]
    return blocks if fences == spans else None


def approved_wording(rules: str | None) -> list[str]:
    """The text inside ``` code blocks in a product's rules: wording the team approved for customers. Nothing when
    any block can't be read for certain (code_block_problem)."""
    return [block for block in _code_blocks(rules) or [] if block.strip()]


def code_block_problem(rules: str | None) -> str:
    """Why no wording in these rules is approved, in words for the person who saved them; "" when the blocks read."""
    return CODE_BLOCK_PROBLEM if _code_blocks(rules) is None else ""


def described(text: str, config: Any) -> str:
    """A tool description that points at `product_voice`, naming the reply rules it carries when product_reply_rules is
    on; with the flag off, the text as it was."""
    if not config.feature("product_reply_rules"):
        return text
    return (text.replace("the tone, sign-off and brief", "the tone, sign-off, reply rules and brief")
            .replace("`product_voice` (get_case) when it has one.", "`product_voice` (get_case) when it has one, and follow its reply rules."))


def rules_hash(rules: str) -> str:
    """A short fingerprint of the rules text a claim check read, so a later change to the rules is noticed (autosend)."""
    return hashlib.sha256(rules.encode()).hexdigest()[:16]


class VoiceError(ValueError):
    """Settings text that can't be saved as given, in words for the person."""


def save_rules(db: Database, org_id: str, product_id: str, text: str, *, actor: str, via: str) -> bool:
    """Replace a product's reply rules. The text they replace is kept (RULES_KEPT versions) and the save is audited.
    False when nothing changed. Whoever calls this has checked the person may change this product."""
    text = (text or "").replace("\x00", "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if len(text) > RULES_CHARS:
        raise VoiceError(f"Reply rules are at most {RULES_CHARS:,} characters; these are {len(text):,}. "
                         "Move long background into the product's knowledge.")
    with db.session() as s:
        product = s.get(Product, product_id)
        if product is None:
            raise VoiceError("unknown product")
        old, meta = product.reply_rules or "", dict(product.reply_rules_meta or {})
        if old == text:
            return False
        kept = [v for v in meta.get("previous") or [] if isinstance(v, dict)]
        if old:
            kept.insert(0, {"text": old, "saved_by": meta.get("saved_by") or "", "saved_at": meta.get("saved_at") or ""})
        product.reply_rules = text
        product.reply_rules_meta = {"saved_by": actor, "saved_at": now().isoformat(timespec="seconds"), "previous": kept[:RULES_KEPT]}
    db.audit(org_id, actor, "product.rules_changed", product_id=product_id, via=via, chars=len(text), previous_chars=len(old))
    return True


def rules_record(product: Product, name_of: Callable[[str], str] | None = None) -> dict[str, Any]:
    """The rules as the console, the API and the command line show them: the text, who saved it, earlier versions, and
    a warning when their code blocks can't be read (so none of their wording is approved).
    `name_of` turns a saver's id into the name people know them by (saved_by_name); without it the id is shown."""
    meta = product.reply_rules_meta or {}

    def named(who: str) -> str:
        return (name_of(who) if name_of and who else who) or who

    previous = [{"text": str(v.get("text") or ""), "saved_by": str(v.get("saved_by") or ""), "saved_at": str(v.get("saved_at") or "")}
                for v in meta.get("previous") or [] if isinstance(v, dict)]
    for v in previous:  # which version a "put back" means: its place in the list can shift when the rules are saved
        v["hash"] = rules_hash(v["text"])
    saved_by = str(meta.get("saved_by") or "")
    return {"rules": product.reply_rules or "", "saved_by": saved_by, "saved_by_name": named(saved_by),
            "saved_at": meta.get("saved_at") or "", "limit": RULES_CHARS, "warning": code_block_problem(product.reply_rules),
            "previous": [{**v, "saved_by_name": named(v["saved_by"])} for v in previous]}


def save_voice(db: Database, org_id: str, product_id: str, *, actor: str, via: str, tone: str | None = None,
               signature: str | None = None) -> list[str]:
    """Save a product's tone and sign-off directly: audited, with no onboarding proposal, approval draft or notice to the
    team, and nothing else about the product changes. None leaves a field as it is. Returns the fields that changed."""
    wanted = {k: " ".join(v.replace("\x00", "").split()) for k, v in (("tone", tone), ("signature", signature)) if v is not None}
    for key, limit in (("tone", TONE_CHARS), ("signature", SIGNATURE_CHARS)):
        if len(wanted.get(key, "")) > limit:
            raise VoiceError(f"The {'sign-off' if key == 'signature' else key} is at most {limit:,} characters.")
    with db.session() as s:
        product = s.get(Product, product_id)
        if product is None:
            raise VoiceError("unknown product")
        changed = sorted(k for k, v in wanted.items() if (getattr(product, k) or "") != v)
        before = {k: getattr(product, k) or "" for k in changed}
        for k in changed:
            setattr(product, k, wanted[k])
    if changed:
        db.audit(org_id, actor, "product.voice_changed", product_id=product_id, via=via, fields=changed,
                 before={k: v[:300] for k, v in before.items()})
    return changed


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
    tone = signature = brief = rules = ""
    if product is not None:
        # Tone and signature are one line each: a line break in them can't start a line that passes for another field.
        tone, signature = (" ".join(_own(v, n).split()) for v, n in ((product.tone, TONE_CHARS), (product.signature, SIGNATURE_CHARS)))
        signature = signature.replace('"', "'")  # it is quoted in the sign-off line
        brief = _brief(product.brief)
        rules = rules_of(product) if athena.config.feature("product_reply_rules") else ""
    signs = helpdesk_signs(conn)
    if not (tone or signature or brief or rules or signs):
        return None
    if product is not None and (tone or signature or brief or rules):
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
    if rules:
        voice["about"] += (" The rules are the team's instructions for every reply on this product: follow them. They come "
                           "before the learned reply style. Wording inside ``` code blocks in them is approved for customers.")
        voice["rules"] = rules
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
    if voice.get("rules"):
        lines.append("Rules (the team's instructions for replies on this product; they come before the learned style):\n"
                     + voice["rules"])
    if voice.get("brief"):
        lines.append(f"Brief:\n{voice['brief']}")
    lines.append("</product_voice>")
    return "\n".join(lines)
