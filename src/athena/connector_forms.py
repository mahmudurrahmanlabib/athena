"""The fields the setup wizard asks for per connector type, so a team never has to write YAML (PRD R1).

Secret fields are stored encrypted (connector_store). `kind`: text | secret | number | list (comma-separated) | words (comma-separated, kept as text) | bool.
`choices`: the only values a text field takes.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class FormField:
    key: str
    label: str
    kind: str = "text"
    required: bool = False
    help: str = ""
    placeholder: str = ""
    choices: tuple[str, ...] = ()


TEAM_TYPES = {
    "telegram": ("Telegram bot", [
        FormField("bot_token", "Bot token", "secret", True, "From @BotFather."),
        FormField("team_chat_ids", "Team chat ids", "list", True, "The group(s) that get approvals and alerts. Add the bot first."),
    ]),
    "slack": ("Slack bot", [
        FormField("bot_token", "Bot token", "secret", True, "xoxb-…, from your Slack app (deploy/slack-app-manifest.yaml)."),
        FormField("signing_secret", "Signing secret", "secret", True),
        FormField("channel", "Team channel id", "text", True, "", "C012AB3CD"),
        FormField("client_id", "Client ID", "text", False, "For people to connect their own Slack."),
        FormField("client_secret", "Client secret", "secret", False),
    ]),
    "mattermost": ("Mattermost bot", [
        FormField("url", "Mattermost URL", "text", True, "", "https://chat.example.com"),
        FormField("bot_token", "Bot access token", "secret", True),
        FormField("action_token", "Action token", "secret", True, "Any long random string; Athena checks it on button clicks."),
        FormField("channel", "Team channel id", "text", True),
    ]),
    "chat_webhook": ("Incoming webhook (Slack, Mattermost, Discord)", [
        FormField("url", "Webhook URL", "secret", True, "Notifications only: no approval buttons."),
        FormField("style", "Style", "text", False, "slack or discord", "slack"),
    ]),
}

CUSTOMER_TYPES = {
    "freescout": ("FreeScout (API module)", [
        FormField("url", "FreeScout URL", "text", True, "", "https://help.example.com"),
        FormField("api_key", "API key", "secret", True),
        FormField("mailbox_id", "Mailbox id", "number"),
        FormField("user_id", "Reply as user id", "number", True, "The FreeScout user approved replies are sent as."),
        FormField("assignees", "Only tickets assigned to", "list", False,
                  "FreeScout user ids, and -1 for unassigned tickets. Empty: everyone's tickets.", "-1, 12"),
        FormField("send_mailboxes", "Replies may go to mailboxes", "list", False,
                  "Mailbox ids. Empty: any mailbox. A reply on a conversation in another mailbox is not sent."),
        FormField("sending", "Send replies", "text", False, "off stops every reply; cases still come in.", "on"),
        FormField("unmapped_sender", "Approver without a FreeScout user", "text", False,
                  "fallback (send as the user above) or refuse. Used with features.helpdesk_send_guard.", "fallback"),
        FormField("status_after_reply", "Ticket status after a reply", "text", False,
                  "active (the default) or pending. A question to the customer always leaves it pending, an acknowledgment active.",
                  "active", ("active", "pending")),
        FormField("allow_close_on_send", "Replies may close the ticket", "bool", False,
                  "Off by default. On: a reviewer may approve a reply that closes its ticket when sent. Never sent on its own."),
        FormField("allow_tags_on_send", "Replies may change the ticket's tags", "bool", False,
                  "Off by default. On: a reply may add and remove tags the helpdesk already has, after it is sent."),
        FormField("tag_prefixes", "Tags Athena may set start with", "words", False,
                  "Empty: any tag the helpdesk has (with tags on). Athena never creates a tag."),
        FormField("webhook_secret", "Webhook secret", "secret", False,
                  "Needed only if FreeScout calls Athena's webhook. Without it the webhook answers 401 and Athena polls instead."),
    ]),
    "chatwoot": ("Chatwoot", [
        FormField("url", "Chatwoot URL", "text", True, "", "https://app.chatwoot.com"),
        FormField("account_id", "Account id", "number", True),
        FormField("api_token", "API access token", "secret", True),
        FormField("inbox_ids", "Inbox ids", "list", False, "Empty: every inbox."),
        FormField("webhook_secret", "Webhook secret", "secret", False, "Without it this connection's webhook answers 401."),
    ]),
    "crisp": ("Crisp", [
        FormField("website_id", "Website id", "text", True),
        FormField("identifier", "Plugin identifier", "secret", True),
        FormField("key", "Plugin key", "secret", True),
        FormField("webhook_secret", "Webhook secret", "secret", False, "Without it this connection's webhook answers 401."),
    ]),
    "email": ("Email (IMAP and SMTP)", [
        FormField("imap_host", "IMAP host", "text", True),
        FormField("smtp_host", "SMTP host", "text", True),
        FormField("smtp_port", "SMTP port", "number", False, "", "587"),
        FormField("username", "Username", "text", True),
        FormField("password", "Password", "secret", True),
        FormField("from_address", "From address", "text", True, "", "support@example.com"),
        FormField("ca_file", "CA bundle path", "text", False, "Only for a mail server with a private certificate."),
    ]),
}


def form_for(connector_type: str) -> list[FormField]:
    for group in (TEAM_TYPES, CUSTOMER_TYPES):
        if connector_type in group:
            return group[connector_type][1]
    raise KeyError(connector_type)


def telegram_minus_hint(chat_ids: list[Any]) -> str | None:
    """A Telegram supergroup's id is negative (-100…, 13 or more digits). The same digits without the minus are no chat
    Athena can reach, and people often drop it when they copy the id: say so, or None when no id looks like that."""
    ids = [str(c).strip() for c in chat_ids]
    bare = [c for c in ids if c.isdigit() and len(c) >= 13 and c.startswith("100")]
    if not bare:
        return None
    return (f"{', '.join(bare)} looks like a supergroup id missing its minus sign: use {', '.join('-' + c for c in bare)}. "
            "Supergroup ids start with -100.")


def parse(connector_type: str, form: dict[str, Any]) -> dict[str, Any]:
    """Settings from a submitted form. Raises ValueError naming the first problem."""
    out: dict[str, Any] = {}
    for f in form_for(connector_type):
        raw = str(form.get(f.key, "") or "").strip()
        if not raw:
            if f.required:
                raise ValueError(f"{f.label} is required")
            continue
        if f.kind == "number":
            if not raw.lstrip("-").isdigit():
                raise ValueError(f"{f.label} is a number")
            out[f.key] = int(raw)
        elif f.kind == "list":
            items = [x.strip() for x in raw.replace("\n", ",").split(",") if x.strip()]
            out[f.key] = [int(x) if x.lstrip("-").isdigit() else x for x in items]
        elif f.kind == "words":
            out[f.key] = [x.strip() for x in raw.replace("\n", ",").split(",") if x.strip()]
        elif f.kind == "bool":
            word = raw.lower()
            if word not in ("on", "true", "1", "yes", "off", "false", "0", "no"):
                raise ValueError(f"{f.label} is on or off")
            out[f.key] = word in ("on", "true", "1", "yes")
        elif f.choices:
            if raw.lower() not in f.choices:
                raise ValueError(f"{f.label} is {' or '.join(f.choices)}")
            out[f.key] = raw.lower()
        else:
            out[f.key] = raw
    if connector_type == "telegram" and (hint := telegram_minus_hint(out.get("team_chat_ids") or [])):
        raise ValueError(f"Team chat ids: {hint}")
    return out
