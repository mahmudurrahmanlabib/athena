"""Tool definitions shared by Athena's built-ins, connectors, and MCP servers."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

ToolHandler = Callable[[dict[str, Any], "ToolContext"], Awaitable[Any]]


@dataclass
class ToolContext:
    """Who is running the tool and on whose behalf."""

    origin: str = "proactive"  # proactive | acp | cli | web | voice
    case_id: str | None = None
    incident_id: str | None = None
    actor: str = "athena"
    operator: str | None = None  # the reviewer answering permission prompts; default: the one marked `acp: true`
    run_id: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)
    # The product (products.id) a chat is about, when the chat app says so: knowledge tools read and write that product's
    # knowledge only. A case's own product wins over it.
    product_id: str | None = None


# ACP kinds that change something: the draft task never lists these as tools to investigate with.
MUTATING_KINDS = frozenset({"edit", "delete", "move", "execute"})


@dataclass
class ToolResult:
    """What a tool gives back when plain text isn't all of it. The picture reaches only models that can be shown one."""

    text: str
    image: bytes | None = None  # a PNG


@dataclass
class Prepared:
    """What Tool.prepare found: the input to run (with what pins it to what the reviewer saw), the change in words, and
    how to let go of what was set aside when the person says no."""

    tool_input: dict[str, Any]
    summary: str
    release: Callable[[], Awaitable[None]]
    evidence: list[str] = field(default_factory=list)  # shown on the draft, like any evidence


@dataclass
class Tool:
    name: str
    description: str
    input_schema: dict[str, Any]
    handler: ToolHandler
    level: int = 0
    # ACP tool-call kind: read | edit | delete | move | search | execute | think | fetch | other
    kind: str = "other"
    source: str = "athena"
    # Never offered to a model: it only runs as an approved action draft (Toolbox.execute_approved via the Dispatcher).
    approved_only: bool = False
    # A change a person asks for in chat (chatsetup.py): it always waits for that person's own confirmation in the chat
    # (an approval card), whatever the policy says, and never turns into a draft for someone else to approve.
    confirm: bool = False
    # Runs before any approval card: raises ValueError with a message the person can act on (who may, what's allowed),
    # or returns the change in plain words for the card ("Set Klasio's First response time goal to 30 min").
    preview: Callable[[dict[str, Any], ToolContext], str] | None = None
    # Runs once the call may go ahead or be asked about: pins down what exactly would happen (the page a click is on), so
    # an approval holds for that and nothing else. Raises ValueError with why it can't.
    prepare: Callable[[dict[str, Any], ToolContext], Awaitable[Prepared]] | None = None
    # The runs (ToolContext.origin) that are offered this tool; None: every run. An MCP server's `origins` set it.
    origins: frozenset[str] | None = None

    def offered_to(self, origin: str | None) -> bool:
        """Whether a run from `origin` sees this tool (None: no run in particular, so every tool)."""
        return self.origins is None or origin is None or origin in self.origins

    def to_api(self) -> dict[str, Any]:
        return {"name": self.name, "description": self.description, "input_schema": self.input_schema}


def schema(properties: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    return {"type": "object", "properties": properties, "required": required or [], "additionalProperties": False}
