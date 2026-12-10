"""Model providers. Pick one with `model.provider` in athena.yaml."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .anthropic import AnthropicProvider
from .antigravity import AntigravityProvider
from .base import BrainUnavailable, Listener, NoModelProvider, NullListener, Provider, ProviderError, RunRequest, RunResult
from .cli import ClaudeCodeProvider, CodexProvider
from .openai_compat import OpenAICompatProvider, OpenRouterProvider

if TYPE_CHECKING:
    from ..config import Config
    from ..tools import Toolbox

# AntigravityProvider is only ever a person's own AI (brain.Brain._personal): `model.provider` in athena.yaml can't name it.
PROVIDERS: dict[str, type[Provider]] = {
    p.name: p for p in (AnthropicProvider, OpenRouterProvider, OpenAICompatProvider, ClaudeCodeProvider, CodexProvider,
                        NoModelProvider, AntigravityProvider)
}


def make_provider(config: Config, toolbox: Toolbox, system_prompt: str, *, client: Any | None = None) -> Provider:
    cls = PROVIDERS.get(config.model.provider)
    if cls is None:
        raise ValueError(f"unknown model.provider '{config.model.provider}'. Choose one of: {', '.join(PROVIDERS)}")
    if cls is AnthropicProvider:
        return AnthropicProvider(config, toolbox, system_prompt, client=client)
    return cls(config, toolbox, system_prompt)


__all__ = [
    "PROVIDERS", "BrainUnavailable", "Listener", "NullListener", "Provider", "ProviderError", "RunRequest", "RunResult",
    "make_provider",
]
