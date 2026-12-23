"""Claude through the official Anthropic SDK, with Athena running the tool loop."""

from __future__ import annotations

import base64
import os
import time
from typing import Any

import anthropic

from .base import BrainUnavailable, Provider, RunRequest, RunResult, race

FALLBACK_BETA = "server-side-fallback-2026-07-01"
DEFAULT_MODEL = "claude-opus-5-5"


class AnthropicProvider(Provider):
    name = "anthropic"
    ledgers_calls = True

    def __init__(self, *args: Any, client: Any | None = None, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self._client = client

    @property
    def model(self) -> str:
        return self.config.model.name or DEFAULT_MODEL

    @property
    def client(self) -> Any:
        if self._unavailable:
            raise BrainUnavailable(self._unavailable)
        if self._client is None:
            cfg = self.config.model
            kwargs: dict[str, Any] = {}
            if cfg.base_url:
                kwargs["base_url"] = cfg.base_url
            if cfg.api_key_env:
                kwargs["api_key"] = os.environ.get(cfg.api_key_env) or None
            try:
                client = anthropic.AsyncAnthropic(**kwargs)
            except Exception as e:
                raise BrainUnavailable(str(e)) from e
            # The SDK builds a client without credentials and only fails at request time; check up front.
            if not (client.api_key or client.auth_token or getattr(client, "credentials", None)):
                raise BrainUnavailable("no Claude credentials: set ANTHROPIC_API_KEY or run `ant auth login`")
            self._client = client
        return self._client

    def check(self) -> None:
        _ = self.client

    async def run(self, req: RunRequest, result: RunResult) -> None:
        cfg = self.config.model
        messages = result.messages
        messages.append({"role": "user", "content": req.task})
        request: dict[str, Any] = {
            "model": self.model,
            "max_tokens": cfg.max_tokens,
            "system": [{"type": "text", "text": self.system_prompt}],
            "tools": self.toolbox.definitions(req.extra_tools, req.ctx.origin),
            "thinking": {"type": "adaptive", "display": "summarized" if cfg.show_thinking else "omitted"},
            "output_config": {"effort": cfg.effort},
            "cache_control": {"type": "ephemeral"},
        }
        if not request["tools"]:  # a run with no tools (the draft verifier, verification.py) sends no tool block
            del request["tools"]
        if cfg.fallbacks:
            request["betas"] = [FALLBACK_BETA]
            request["fallbacks"] = "default"

        try:
            for _ in range(cfg.max_turns):
                if req.cancel is not None and req.cancel.is_set():
                    result.stop_reason = "cancelled"
                    return
                started = time.monotonic()
                try:
                    response = await race(self.client.beta.messages.create(**request, messages=messages), req.cancel)
                except Exception:
                    self.note_call(req, started=started, outcome="error")
                    raise
                if response is None:
                    self.note_call(req, started=started, outcome="cancelled")
                    result.stop_reason = "cancelled"
                    return
                usage = response.usage
                result.input_tokens += (usage.input_tokens or 0) + (getattr(usage, "cache_read_input_tokens", 0) or 0)
                result.output_tokens += usage.output_tokens or 0
                read = getattr(usage, "cache_read_input_tokens", 0) or 0
                written = getattr(usage, "cache_creation_input_tokens", 0) or 0
                served = getattr(response, "model", None)
                self.note_call(req, started=started, model=served if isinstance(served, str) and served else self.model,
                               input_tokens=(usage.input_tokens or 0) + read + written, output_tokens=usage.output_tokens or 0,
                               cache_read_tokens=read, cache_write_tokens=written)
                messages.append({"role": "assistant", "content": response.content})  # full blocks, append-only

                texts = []
                for block in response.content:
                    if block.type == "thinking" and getattr(block, "thinking", ""):
                        await req.listener.thought(block.thinking)
                    elif block.type == "text" and block.text:
                        texts.append(block.text)
                        await req.listener.text(block.text)
                if texts:
                    result.text = "\n".join(texts)

                if response.stop_reason == "pause_turn":
                    continue
                if response.stop_reason in ("refusal", "max_tokens"):
                    result.stop_reason = response.stop_reason
                    return
                tool_uses = [b for b in response.content if b.type == "tool_use"]
                if not tool_uses:
                    result.stop_reason = "end_turn"
                    return

                results = []
                for tu in tool_uses:  # sequential: tools touch the same case state
                    outcome = await self.call_tool(req, result, tu.id, tu.name, tu.input if isinstance(tu.input, dict) else {})
                    block: dict[str, Any] = {"type": "tool_result", "tool_use_id": tu.id, "content": outcome.content}
                    if outcome.image is not None:  # a screenshot, only when the Browser page's setting lets the AI see it
                        block["content"] = [{"type": "text", "text": outcome.content}, {"type": "image", "source": {
                            "type": "base64", "media_type": "image/png", "data": base64.b64encode(outcome.image).decode()}}]
                    if outcome.is_error:
                        block["is_error"] = True
                    results.append(block)
                messages.append({"role": "user", "content": results})  # all results in one message
            result.stop_reason = "max_turn_requests"
        except anthropic.AuthenticationError as e:
            self.mark_unavailable("Claude credentials were rejected")  # stop retrying every tick
            raise BrainUnavailable(f"Claude credentials were rejected: {e.message}") from e
        finally:
            _drop_pictures(messages)

    def seal(self, messages: list[Any]) -> list[Any]:
        if messages and messages[-1].get("role") == "assistant":
            pending = [b for b in messages[-1]["content"] if getattr(b, "type", None) == "tool_use"]
            if pending:
                messages.append({"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": b.id, "content": "Cancelled by the operator.", "is_error": True}
                    for b in pending]})
        return messages


def _drop_pictures(messages: list[Any]) -> None:
    """A picture is for the run it was taken in. The stored conversation keeps the words around it, not the image."""
    for m in messages:
        for block in m["content"] if isinstance(m, dict) and isinstance(m.get("content"), list) else []:
            if isinstance(block, dict) and block.get("type") == "tool_result" and isinstance(block.get("content"), list):
                block["content"] = "\n".join(str(b.get("text") or "") for b in block["content"] if b.get("type") == "text")
