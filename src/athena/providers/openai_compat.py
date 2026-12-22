"""OpenAI-compatible Chat Completions: OpenRouter, OpenAI, Ollama, vLLM, LM Studio, Groq, Together, ...

Athena runs the tool loop itself, so the autonomy gate, approvals, and ACP permission prompts work the same
as with the Anthropic provider.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from typing import Any, ClassVar

import httpx

from .base import BrainUnavailable, Provider, ProviderError, RunRequest, RunResult, race

log = logging.getLogger("athena.providers.openai")

RETRYABLE = {408, 409, 425, 429, 500, 502, 503, 504}


class OpenAICompatProvider(Provider):
    name = "openai"
    ledgers_calls = True
    default_base_url: ClassVar[str] = "https://api.openai.com/v1"
    default_key_env: ClassVar[str] = "OPENAI_API_KEY"
    default_model: ClassVar[str | None] = None

    def __init__(self, *args: Any, transport: httpx.AsyncBaseTransport | None = None, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self._transport = transport  # tests inject a mock transport

    @property
    def model(self) -> str | None:
        return self.config.model.name or self.default_model

    @property
    def base_url(self) -> str:
        return (self.config.model.base_url or self.default_base_url).rstrip("/")

    @property
    def api_key(self) -> str | None:
        return os.environ.get(self.config.model.api_key_env or self.default_key_env) or None

    @property
    def key_required(self) -> bool:
        # Local servers (Ollama, LM Studio, vLLM) usually need no key; hosted APIs do.
        return self.base_url == self.default_base_url.rstrip("/")

    def check(self) -> None:
        if self._unavailable:
            raise BrainUnavailable(self._unavailable)
        if not self.model:
            raise BrainUnavailable(f"model.name is required for provider '{self.name}'")
        if self.key_required and not self.api_key:
            raise BrainUnavailable(f"no API key: set {self.config.model.api_key_env or self.default_key_env}")

    def headers(self) -> dict[str, str]:
        h = {"Content-Type": "application/json"}
        if self.api_key:
            h["Authorization"] = f"Bearer {self.api_key}"
        return h

    def body(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> dict[str, Any]:
        cfg = self.config.model
        # A run with no tools (the draft verifier, verification.py) sends none: some servers refuse an empty list.
        body: dict[str, Any] = {"model": self.model, "messages": messages, **({"tools": tools} if tools else {})}
        if self.base_url == "https://api.openai.com/v1":
            body["max_completion_tokens"] = cfg.max_tokens
            body["reasoning_effort"] = {"xhigh": "high", "max": "high"}.get(cfg.effort, cfg.effort)
        else:
            body["max_tokens"] = cfg.max_tokens
        return body

    def new_history(self) -> list[Any]:
        return [{"role": "system", "content": self.system_prompt}]

    async def run(self, req: RunRequest, result: RunResult) -> None:
        self.check()
        cfg = self.config.model
        messages = result.messages
        if not messages or messages[0].get("role") != "system":
            messages.insert(0, {"role": "system", "content": self.system_prompt})
        messages.append({"role": "user", "content": req.task})
        tools = [{"type": "function", "function": {"name": t["name"], "description": t["description"], "parameters": t["input_schema"]}}
                 for t in self.toolbox.definitions(req.extra_tools, req.ctx.origin)]

        async with httpx.AsyncClient(timeout=httpx.Timeout(600.0, connect=15.0), transport=self._transport) as http:
            for _ in range(cfg.max_turns):
                if req.cancel is not None and req.cancel.is_set():
                    result.stop_reason = "cancelled"
                    return
                started = time.monotonic()
                try:
                    data = await race(self._post(http, self.body(messages, tools)), req.cancel)
                except Exception:
                    self.note_call(req, started=started, outcome="error")
                    raise
                if data is None:
                    self.note_call(req, started=started, outcome="cancelled")
                    result.stop_reason = "cancelled"
                    return
                usage = data.get("usage") or {}
                result.input_tokens += int(usage.get("prompt_tokens") or 0)
                result.output_tokens += int(usage.get("completion_tokens") or 0)
                self.note_usage(req, started, data)
                choice = (data.get("choices") or [{}])[0]
                msg = choice.get("message") or {}
                finish = choice.get("finish_reason")
                calls = msg.get("tool_calls") or []

                reasoning = msg.get("reasoning") or msg.get("reasoning_content")
                if isinstance(reasoning, str) and reasoning.strip() and self.config.model.show_thinking:
                    await req.listener.thought(reasoning)
                text = msg.get("content") or ""
                if isinstance(text, list):  # some servers return content parts
                    text = "".join(p.get("text", "") for p in text if isinstance(p, dict))
                if text:
                    result.text = text
                    await req.listener.text(text)

                assistant: dict[str, Any] = {"role": "assistant", "content": text or None}
                if calls:
                    assistant["tool_calls"] = calls
                messages.append(assistant)

                if not calls:
                    result.stop_reason = "max_tokens" if finish == "length" else ("refusal" if finish == "content_filter" else "end_turn")
                    return
                for call in calls:
                    fn = call.get("function") or {}
                    try:
                        args = json.loads(fn.get("arguments") or "{}")
                        if not isinstance(args, dict):
                            raise ValueError("arguments must be a JSON object")
                    except ValueError as e:
                        content = f"Invalid JSON arguments for {fn.get('name')}: {e}. Call the tool again with valid JSON."
                        await req.listener.tool_end(call.get("id", ""), fn.get("name", ""), content, True)
                        messages.append({"role": "tool", "tool_call_id": call.get("id"), "content": content})
                        continue
                    outcome = await self.call_tool(req, result, call.get("id", ""), fn.get("name", ""), args)
                    content = f"ERROR: {outcome.content}" if outcome.is_error else outcome.content
                    messages.append({"role": "tool", "tool_call_id": call.get("id"), "content": content})
            result.stop_reason = "max_turn_requests"

    def note_usage(self, req: RunRequest, started: float, data: dict[str, Any]) -> None:
        """The ledger row for one completion. OpenRouter says what the call cost (`usage.cost`); otherwise the price
        table prices the tokens, cached prompt tokens at the cache-read price."""
        usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        details = usage.get("prompt_tokens_details") if isinstance(usage.get("prompt_tokens_details"), dict) else {}
        cost = usage.get("cost")
        served = data.get("model")
        self.note_call(req, started=started, model=served if isinstance(served, str) and served else self.model,
                       input_tokens=int(usage.get("prompt_tokens") or 0), output_tokens=int(usage.get("completion_tokens") or 0),
                       cache_read_tokens=int(details.get("cached_tokens") or 0),
                       cost_usd=float(cost) if isinstance(cost, int | float) and not isinstance(cost, bool) else None)

    async def _post(self, http: httpx.AsyncClient, body: dict[str, Any]) -> dict[str, Any]:
        delay = 2.0
        for attempt in range(4):
            try:
                r = await http.post(f"{self.base_url}/chat/completions", headers=self.headers(), json=body)
            except httpx.TransportError as e:
                if attempt == 3:
                    raise ProviderError(f"{self.name}: connection failed: {e}") from e
                await asyncio.sleep(delay)
                delay *= 2
                continue
            # A rejected key or no credits left stops every run, so the provider is marked down (it is tried again after
            # a few minutes). A 403 about one request (a model or content refused) fails only that request.
            if r.status_code == 401 or (r.status_code == 403 and any(w in r.text.lower() for w in ("key", "auth"))):
                self.mark_unavailable(f"{self.name} rejected the API key ({r.status_code})")
                raise BrainUnavailable(f"{self.name} rejected the API key: {r.text[:300]}")
            if r.status_code == 402:
                self.mark_unavailable(f"{self.name} is out of credits (402)")
                raise BrainUnavailable(f"{self.name} is out of credits: {r.text[:300]}")
            if r.status_code in RETRYABLE and attempt < 3:
                await asyncio.sleep(float(r.headers.get("retry-after") or delay))
                delay *= 2
                continue
            if r.status_code >= 400:
                raise ProviderError(f"{self.name} {r.status_code}: {r.text[:500]}")
            data = r.json()
            if "error" in data and not data.get("choices"):
                raise ProviderError(f"{self.name}: {json.dumps(data['error'])[:500]}")
            return data
        raise ProviderError(f"{self.name}: retries exhausted")

    def seal(self, messages: list[Any]) -> list[Any]:
        if messages and messages[-1].get("role") == "assistant" and messages[-1].get("tool_calls"):
            for call in messages[-1]["tool_calls"]:
                messages.append({"role": "tool", "tool_call_id": call.get("id"), "content": "Cancelled by the operator."})
        return messages


class OpenRouterProvider(OpenAICompatProvider):
    name = "openrouter"
    default_base_url = "https://openrouter.ai/api/v1"
    default_key_env = "OPENROUTER_API_KEY"
    default_model = "anthropic/claude-opus-5.5"

    @property
    def key_required(self) -> bool:
        return True

    def headers(self) -> dict[str, str]:
        return {**super().headers(), "HTTP-Referer": self.config.web.public_url, "X-Title": "Athena"}

    def body(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> dict[str, Any]:
        body = {"model": self.model, "messages": messages, **({"tools": tools} if tools else {}), "max_tokens": self.config.model.max_tokens}
        effort = {"max": "high", "xhigh": "high"}.get(self.config.model.effort, self.config.model.effort)
        body["reasoning"] = {"effort": effort}
        return body
