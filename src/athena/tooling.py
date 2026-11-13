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

    def to_api(self) -> dict[str, Any]:
        return {"name": self.name, "description": self.description, "input_schema": self.input_schema}


def schema(properties: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    return {"type": "object", "properties": properties, "required": required or [], "additionalProperties": False}
