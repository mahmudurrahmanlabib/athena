"""What a teammate's chat message wants (sprint task O, issue #110): Jev reads the intent, code decides where it goes.

| Jev says        | Where it goes (connectors/chat_bot.py)                                                   |
|-----------------|------------------------------------------------------------------------------------------|
| a command       | commands.py at once, as `/athena <command>` would: the same person, permissions and scope |
| an approval     | nowhere: the reply points at the card, whose buttons carry the revision and hash          |
| chit-chat       | a short fixed reply                                                                       |
| a question      | the knowledge base, then the AI                                                           |
| not sure, or no answer | treated as a question, as before Jev                                               |

Jev only routes. Nothing here approves, rejects, sends or changes anything, whatever a message says or Jev makes of it: the
commands it can reach only read, and an approval is a person's click that the dispatcher checks.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from . import jev as J

INTENTS = {
    "question": "They want to know or work something out, or ask Athena to look into, write or draft something.",
    "command": "They want one of Athena's lists shown: the inbox, the waiting approvals, one case's record, today's briefing, "
               "who is on shift, or which monitored sites are up or down.",
    "approval": "They tell Athena to approve, send, reject or cancel a draft or an action that waits for a person.",
    "chit_chat": "A greeting, a thank-you or small talk that asks for nothing and answers nothing Athena asked.",
}
COMMANDS = {  # the read-only commands of chat_bot.SLASH_COMMANDS
    "inbox": "The cases that need attention.",
    "approvals": "The drafts waiting for approval.",
    "case": "One case's record, by its id.",
    "briefing": "Today's briefing.",
    "status": "Whether Athena is on duty and who is on shift.",
    "monitor": "Which sites or servers are up or down right now, from the uptime monitor.",
    "other": "None of these lists.",
}
_CASE_ID = re.compile(r"\bcase_[0-9a-f]{6,}\b")


@dataclass(frozen=True)
class Intent:
    kind: str  # one of INTENTS
    command: str = ""  # "inbox", "case case_123": what follows /athena (kind command)
    why: str = ""  # Jev's answer in numbers, for the audit log


def questions() -> dict[str, dict[str, Any]]:
    return {"intent": J.choice("What does the teammate want from Athena, a support assistant, with `message`?", INTENTS),
            "command": J.choice("If `message` asks for one of Athena's lists, which one?", COMMANDS)}


def _sure(a: J.Answer) -> bool:
    return float(a.probabilities.get(str(a.value), a.confidence)) > J.YES


def decide(answers: dict[str, J.Answer] | None, text: str, case_id: str | None = None) -> Intent:
    """The intent to act on. Anything Jev isn't sure of is a question. `case_id`: the case the thread is about."""
    if answers is None:
        return Intent("question", why="Jev unavailable")
    intent, command = answers["intent"], answers["command"]
    if intent.value not in INTENTS or not _sure(intent):
        return Intent("question", why=f"not sure: {intent.reason}")
    if intent.value != "command":
        return Intent(str(intent.value), why=intent.reason)
    why = f"{intent.reason}; {command.reason}"
    if command.value == "other" or not _sure(command):
        return Intent("question", why=why)
    if command.value == "case":
        named = _CASE_ID.search(text)
        target = named.group(0) if named else case_id
        return Intent("command", f"case {target}", why) if target else Intent("question", why=why)
    return Intent("command", str(command.value), why)
