"""The new Slack approval card (`features: {card_actions: true}`): everything about it that is Slack's own.

Slack.blocks builds every card's text and today's row of buttons: Approve, Reject and the links. For a reply to a
customer, with the flag on, `rows` lays that row out again around what card_actions.py offers:

    [Approve] [Redraft…] [Edit…] [Skip] [Investigate]     and [Stop] while the reply is scheduled to send itself
    [Quick rewrite] [More] [Edit in console] [FreeScout #4821]

and for a proposal to close without a reply:

    [Close, no reply] [Write a reply instead] [Closing reply] [Skip] [Edit in console] [FreeScout #4821]

More is one menu (Slack draws its arrow); its groups hold the choices (`more_groups`): Snooze, No reply needed, Assign
to, Teach a rule. Every other card keeps today's row, and so does every card while the flag is off. `layout` is the one list all of this is built from: a new button, menu or group is
one more line there, and what a press of it does goes in card_actions.py (ACTIONS, CHOICES).

A button carries the draft, its revision and the start of its hash (chat_bot.approval_key), as Approve does. A menu
has no value of its own, so each of its options carries "<choice>|<that key>", and `value_of` reads what was chosen. A
card that was closed can keep buttons (`closed`): the ones cards.close was given.

Slack refuses a whole message for one field that is too long. What is held here: at most 25 elements in a row, 75
characters on a button or an option, 150 in an option's value, 100 options in a group, 255 in an action id.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .chat_bot import Button, approval_key

BLOCK = "athena_draft"  # the id of today's row; the new card's first row keeps it, the next ones count on from it
MAX_ELEMENTS = 25  # in one row
MAX_WORDS = 75  # on a button, on a menu's option, over a group
MAX_VALUE = 150  # characters an option carries
MAX_OPTIONS = 100  # in one group, and groups in one menu
# Where today's buttons go in the new rows: Approve, and the links (console, ticket). Reject has no place there: Redraft
# and Skip say what a reject meant.
APPROVE, LINKS = "approve", "links"
PROPOSAL = "no_reply"  # no_reply.KIND: a draft that proposes to close without a reply
APPROVE_ACTION = "athena_approve"  # slack.APPROVE, which imports this module


@dataclass(frozen=True)
class Press:
    """A button: what it says, the card_actions id a press sends, and when it is on the card (always, without `when`)."""

    label: str
    action: str
    when: Callable[[Any, dict[str, Any]], bool] | None = None
    style: str | None = None  # primary | danger


@dataclass(frozen=True)
class Group:
    """One group of a menu: its heading, and each choice as (the words, what card_actions knows it as). `more` gives the
    choices that depend on the draft, after the fixed ones. A group that comes out empty is left off the card."""

    label: str
    choices: tuple[tuple[str, str], ...] = ()
    more: Callable[[Any, dict[str, Any]], list[tuple[str, str]]] | None = None


@dataclass(frozen=True)
class Menu:
    """A menu: the words on it while nothing is chosen, the card_actions id a choice is sent under, and its groups."""

    label: str
    action: str
    groups: tuple[Group, ...]


def layout(kind: str = "reply") -> list[list[Press | Menu | str]]:
    """The rows of a reply card, or of the card of a proposal to close without one, top to bottom, each from
    left to right: the one list its buttons and menus are in.
    APPROVE and LINKS stand for today's buttons. A new button, menu or group is one more line here."""
    from .. import card_actions as do  # it imports the dispatcher, which imports the connectors

    if kind == PROPOSAL:
        return [[APPROVE, Press("Write a reply instead", do.INSTEAD), Press("Closing reply", do.CLOSING), Press("Skip", do.SKIP), LINKS]]
    return [
        [APPROVE, Press("Redraft…", do.REDRAFT), Press("Edit…", do.EDIT), Press("Skip", do.SKIP), Press("Investigate", do.DIG),
         Press("Stop", do.STOP, when=do.scheduled)],
        [Menu("Quick rewrite", do.QUICK, (Group("Rewrite it", tuple((p.label, key) for key, p in do.PRESETS.items())),)),
         Menu("More", do.MORE, more_groups()), LINKS],
    ]


def more_groups() -> tuple[Group, ...]:
    """The groups of the More menu, top to bottom. A new group is one more line here."""
    from .. import card_actions as do  # as above

    return (
        Group("Snooze", (("1 hour", do.SNOOZE_1H), ("3 hours", do.SNOOZE_3H), ("Tomorrow 11:00", do.SNOOZE_TOMORROW))),
        Group("No reply needed", (("Close: spam", "close_spam"), ("Close: merged or duplicate", "close_duplicate"),
                                  ("Close: nothing to answer", "close_nothing"), ("Leave open, no reply", do.LEAVE_OPEN))),
        Group("Assign to", more=do.assignees),
        Group("Teach a rule", (("How replies are written…", do.TEACH_WRITING), ("Leave tickets like this alone…", do.TEACH_LEAVE))),
    )


def rows(bot: Any, draft: dict[str, Any], buttons: list[dict[str, Any]]) -> list[dict[str, Any]] | None:
    """Slack.blocks, where today's row is built: `buttons` is that row. Returns the new card's rows to show in its
    place, or None when today's row stands (the flag is off, or the card is not a reply to a customer)."""
    from .. import card_actions

    athena = bot.ctx.runtime
    if athena is None or not card_actions.offered(athena, draft):
        return None
    key = approval_key(draft)
    today = {APPROVE: [b for b in buttons if b["action_id"] == APPROVE_ACTION], LINKS: [b for b in buttons if b.get("url")]}
    if draft.get("kind") == PROPOSAL:  # the same button: approving a proposal is what closes the ticket
        today[APPROVE] = [{**b, "text": _words("Close, no reply")} for b in today[APPROVE]]
    out: list[dict[str, Any]] = []
    for row in layout(str(draft.get("kind"))):
        elements: list[dict[str, Any]] = []
        for item in row:
            if isinstance(item, str):
                elements += today[item]
            elif isinstance(item, Menu):
                elements.append(_menu(item, key, athena, draft))
            elif item.when is None or item.when(athena, draft):
                elements.append(bot.button(Button(item.label, item.action, key, style=item.style)))
        if elements:
            block_id = BLOCK if not out else f"{BLOCK}_{len(out) + 1}"
            out.append({"type": "actions", "block_id": block_id, "elements": elements[:MAX_ELEMENTS]})
    return out


def _menu(menu: Menu, key: str, athena: Any, draft: dict[str, Any]) -> dict[str, Any]:
    groups = []
    for group in menu.groups[:MAX_OPTIONS]:
        choices = [*group.choices, *(group.more(athena, draft) if group.more is not None else [])]
        options = [{"text": _words(words), "value": value} for words, choice in choices[:MAX_OPTIONS]
                   if len(value := f"{choice}|{key}") <= MAX_VALUE]
        if options:
            groups.append({"label": _words(group.label), "options": options})
    return {"type": "static_select", "action_id": menu.action, "placeholder": _words(menu.label), "option_groups": groups}


async def open_form(bot: Any, trigger: str, callback: str, title: str, inputs: list[Any], meta: dict[str, Any], *,
                    submit: str = "Save") -> None:
    """A form of the new card (card_actions.Input fields). It comes back to card_actions.check, then to its handler in
    FORMS, with each field's value under its name."""
    await bot.call("views.open", trigger_id=trigger, view={
        "type": "modal", "callback_id": callback, "private_metadata": json.dumps(meta),
        "title": {"type": "plain_text", "text": title[:24]}, "submit": {"type": "plain_text", "text": submit[:24]},
        "close": {"type": "plain_text", "text": "Cancel"}, "blocks": [_input(i) for i in inputs]})


def _input(field: Any) -> dict[str, Any]:
    element: dict[str, Any] = {"action_id": field.name}
    if field.kind == "text":
        element.update(type="plain_text_input", multiline=field.multiline, **({"max_length": field.max_length} if field.max_length else {}),
                       **({"initial_value": field.value} if field.value else {}))
    else:
        options = [{"text": _words(words), "value": value} for words, value in field.choices[:MAX_OPTIONS]]
        element.update(type="static_select" if field.kind == "select" else "radio_buttons", options=options)
        if (first := next((o for o in options if o["value"] == field.value), None)) is not None:
            element["initial_option"] = first
    return {"type": "input", "block_id": field.name, "label": {"type": "plain_text", "text": field.label}, "element": element,
            "optional": field.optional,
            **({"hint": {"type": "plain_text", "text": field.hint}} if field.hint else {})}


def _words(text: str) -> dict[str, str]:
    return {"type": "plain_text", "text": text[:MAX_WORDS]}


def closed(bot: Any, draft: dict[str, Any]) -> list[dict[str, Any]]:
    """Slack.blocks, after the line that says how a card ended: the buttons cards.close left on it, as one row. Nothing
    for a card that was closed without any, which is every card while the flag is off."""
    from ..cards import BUTTONS  # it imports the dispatcher, which imports the connectors

    kept = [bot.button(b) for b in draft.get(BUTTONS) or []]
    return [{"type": "actions", "block_id": BLOCK, "elements": kept[:MAX_ELEMENTS]}] if kept else []


def value_of(element: dict[str, Any]) -> str:
    """What a pressed button, a menu or a form's field sent: its own value, or the value of what was chosen in it (a
    menu, radio buttons and a select have none of their own)."""
    return str(element.get("value") or (element.get("selected_option") or {}).get("value") or "")
