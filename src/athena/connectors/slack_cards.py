"""The new Slack approval card (`features: {card_actions: true}`): everything about it that is Slack's own.

Slack.blocks builds every card's text and today's row of buttons: Approve, Reject and the links. For a reply to a
customer, with the flag on, `rows` lays that row out again around what card_actions.py offers:

    [Approve] [Reject] [Skip]               and [Stop] while the reply is scheduled to send itself
    [More]  [Edit in console] [FreeScout #4821]

More is one menu (Slack draws its arrow); its groups hold the choices. Every other card keeps today's row, and so does
every card while the flag is off. `layout` is the one list all of this is built from: a new button, menu or group is
one more line there, and what a press of it does goes in card_actions.py (ACTIONS, CHOICES).

A button carries the draft, its revision and the start of its hash (chat_bot.approval_key), as Approve does. A menu
has no value of its own, so each of its options carries "<choice>|<that key>", and `value_of` reads what was chosen. A
card that was closed can keep buttons (`closed`): the ones cards.close was given.

Slack refuses a whole message for one field that is too long. What is held here: at most 25 elements in a row, 75
characters on a button or an option, 150 in an option's value, 100 options in a group, 255 in an action id.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .chat_bot import Button, approval_key

BLOCK = "athena_draft"  # the id of today's row; the new card's first row keeps it, the next ones count on from it
MAX_ELEMENTS = 25  # in one row
MAX_WORDS = 75  # on a button, on a menu's option, over a group
MAX_OPTIONS = 100  # in one group, and groups in one menu
# Where today's buttons go in the new rows: the ones that decide (Approve, Reject), and the links (console, ticket).
DECIDE, LINKS = "decide", "links"


@dataclass(frozen=True)
class Press:
    """A button: what it says, the card_actions id a press sends, and when it is on the card (always, without `when`)."""

    label: str
    action: str
    when: Callable[[Any, dict[str, Any]], bool] | None = None
    style: str | None = None  # primary | danger


@dataclass(frozen=True)
class Group:
    """One group of a menu: its heading, and each choice as (the words, what card_actions knows it as)."""

    label: str
    choices: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class Menu:
    """A menu: the words on it while nothing is chosen, the card_actions id a choice is sent under, and its groups."""

    label: str
    action: str
    groups: tuple[Group, ...]


def layout() -> list[list[Press | Menu | str]]:
    """The rows of a reply card, top to bottom, each from left to right: the one list its buttons and menus are in.
    DECIDE and LINKS stand for today's buttons. A new button, menu or group is one more line here."""
    from .. import card_actions as do  # it imports the dispatcher, which imports the connectors

    return [
        [DECIDE, Press("Skip", do.SKIP), Press("Stop", do.STOP, when=do.scheduled)],
        [Menu("More", do.MORE, (Group("Snooze", (("1 hour", do.SNOOZE_1H), ("3 hours", do.SNOOZE_3H),
                                                 ("Tomorrow 11:00", do.SNOOZE_TOMORROW))),)), LINKS],
    ]


def rows(bot: Any, draft: dict[str, Any], buttons: list[dict[str, Any]]) -> list[dict[str, Any]] | None:
    """Slack.blocks, where today's row is built: `buttons` is that row. Returns the new card's rows to show in its
    place, or None when today's row stands (the flag is off, or the card is not a reply to a customer)."""
    from .. import card_actions

    athena = bot.ctx.runtime
    if athena is None or not card_actions.offered(athena, draft):
        return None
    key = approval_key(draft)
    today = {DECIDE: [b for b in buttons if not b.get("url")], LINKS: [b for b in buttons if b.get("url")]}
    out: list[dict[str, Any]] = []
    for row in layout():
        elements: list[dict[str, Any]] = []
        for item in row:
            if isinstance(item, str):
                elements += today[item]
            elif isinstance(item, Menu):
                elements.append(_menu(item, key))
            elif item.when is None or item.when(athena, draft):
                elements.append(bot.button(Button(item.label, item.action, key, style=item.style)))
        if elements:
            block_id = BLOCK if not out else f"{BLOCK}_{len(out) + 1}"
            out.append({"type": "actions", "block_id": block_id, "elements": elements[:MAX_ELEMENTS]})
    return out


def _menu(menu: Menu, key: str) -> dict[str, Any]:
    groups = [{"label": _words(g.label), "options": [{"text": _words(words), "value": f"{choice}|{key}"}
                                                    for words, choice in g.choices[:MAX_OPTIONS]]} for g in menu.groups[:MAX_OPTIONS]]
    return {"type": "static_select", "action_id": menu.action, "placeholder": _words(menu.label), "option_groups": groups}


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
