"""Jev: typed judgments (TypeSafe's System One model), served through OpenRouter (features.jev).

Jev answers one kind of thing: a typed question about text Athena already has. A Choice among named options, a Noul
(the probability a statement is true), or a Score on levels described in words. It never writes a reply and never
decides what to do: "judgments from Jev, decisions in code". The code that asks reads the typed answer and decides.

Every ask returns None when Jev can't answer (flag off, no key, over today's budget, a timeout, an answer that doesn't
parse). A caller then falls back to its own code rule, the way it worked before Jev; it never reads None as "no".

The request is TypeSafe's own (`state` + `questions`, docs.typesafe.ai/go/api). `jev.endpoint: openrouter` sends it as
the user message of an OpenRouter chat completion with the model `~typesafe/jev-latest`; `typesafe` posts it straight
to TypeSafe's /v1/systemone. Both answers are read by the same strict parser.
"""

from __future__ import annotations

import json
import logging
import os
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any

import httpx

from .db import now
from .redact import forget_known

if TYPE_CHECKING:
    from .config import Config
    from .db import Database

log = logging.getLogger("athena.jev")

NS = "jev"  # kv: spend per day, and the health marker
OPENROUTER_URL = "https://openrouter.ai/api/v1"
TYPESAFE_URL = "https://api.typesafe.ai/v1"
# TypeSafe's list price ($0.042 per million input tokens; output is free), for a reply that doesn't carry its own cost.
PRICE_PER_INPUT_TOKEN = 0.042 / 1_000_000
YES, NO = 0.7, 0.3  # a Noul above YES reads as yes, below NO as no; between them the question isn't settled

# Model-call ledger (sprint task D, ledger.py): every Jev call is handed to each hook here and on the client's own `hooks`
# as one dict {provider, model, purpose, question_ids, case_id, latency_ms, cost_usd, input_tokens, ok, error}. Athena
# puts its ledger on its own client (Jev.hooks, runtime.py), so two Athenas in one process never write each other's rows.
ledger_hooks: list[Callable[[dict[str, Any]], None]] = []


class JevError(Exception):
    """Jev couldn't answer: the transport failed, or the answer didn't parse. Callers of ask() never see it."""


@dataclass
class Answer:
    """One typed answer. `value` is the Choice's option, the Score (0 to 1, 0 = the first level), or for a yes/no
    question True, False or None when the question isn't settled (a Noul between NO and YES)."""

    value: Any
    confidence: float  # how concentrated the answer is (TypeSafe's own `confidence`; for a Noul, its distance from 0.5)
    reason: str  # a short line for the trace: what Jev said, in numbers
    probabilities: dict[str, float] = field(default_factory=dict)
    raw: dict[str, Any] = field(default_factory=dict, repr=False)


def choice(question: str, options: dict[str, str]) -> dict[str, Any]:
    """A Choice question. Option names are sent to the model, so name them by what they mean."""
    if not options:
        raise ValueError("a choice needs at least one option")
    return {"type": "choice", "instructions": question, "criteria": dict(options)}


def score(question: str, levels: list[str]) -> dict[str, Any]:
    """A Score question on 2 to 10 levels, each described as a situation, lowest first."""
    if not 2 <= len(levels) <= 10:
        raise ValueError("a score needs 2 to 10 levels")
    return {"type": "score", "instructions": question, "criteria": list(levels)}


def noul(question: str, *, true: str | None = None, false: str | None = None) -> dict[str, Any]:
    """A yes/no question; `true` and `false` describe each case as a concrete situation."""
    q: dict[str, Any] = {"type": "noul", "instructions": question}
    if true or false:
        q["criteria"] = {"true": true, "false": false}
    return q


class Jev:
    def __init__(self, config: Config, db: Database, *, transport: httpx.AsyncBaseTransport | None = None,
                 clock: Callable[[], datetime] = now):
        self.config = config
        self.db = db
        self.transport = transport  # tests: httpx.MockTransport
        self.clock = clock
        self.hooks: list[Callable[[dict[str, Any]], None]] = []  # this client's own ledger hooks (see ledger_hooks)

    # ----- whether Jev can be asked ---------------------------------------------------

    @property
    def cfg(self) -> Any:
        return self.config.jev

    @property
    def enabled(self) -> bool:
        return self.config.feature("jev") and bool(self.cfg.enabled)

    def api_key(self) -> str | None:
        return os.environ.get(self.cfg.api_key_env or "") or None

    def unavailable_reason(self) -> str | None:
        """Why nothing would be asked now, in a few words, or None when Jev can be asked."""
        if not self.config.feature("jev"):
            return "Jev is off (features.jev)"
        if not self.cfg.enabled:
            return "Jev is switched off (jev.enabled)"
        if not self.api_key():
            return f"no Jev key: set {self.cfg.api_key_env} in .env"
        if self.spent_today() >= self.cfg.daily_budget_usd:
            return f"today's Jev budget (${self.cfg.daily_budget_usd:.2f}) is spent"
        return None

    def _day(self) -> str:
        return self.clock().date().isoformat()

    def spent_today(self) -> float:
        return float((self.db.kv_get(NS, "spend") or {}).get(self._day(), 0.0))

    def _spend(self, usd: float) -> None:
        if usd <= 0:
            return
        day = self._day()
        spend = self.db.kv_get(NS, "spend") or {}
        self.db.kv_set(NS, "spend", {day: float(spend.get(day, 0.0)) + usd})  # only today's total is kept

    # ----- asking ---------------------------------------------------------------------

    async def ask(self, questions: dict[str, dict[str, Any]], state: Any, *, purpose: str = "",
                  case_id: str | None = None, asker: str | None = None) -> dict[str, Answer] | None:
        """Ask several questions over one state in one request (the state is read and paid for once). Returns every
        answer keyed by question id, or None when Jev can't answer them all. `asker`: who asked, for the ledger."""
        if not questions or self.unavailable_reason() is not None:
            return None
        request = {"model": self.cfg.model, "state": state, "questions": questions}
        started = time.monotonic()
        error: str | None = None
        cost = 0.0
        tokens = 0
        answers: dict[str, Answer] | None = None
        for attempt in (1, 2):  # one retry: a timeout or a garbled answer is often a one-off
            try:
                body = await self._post(request)
                raw, cost, tokens = self._unwrap(body)
                answers = {qid: parse_answer(questions[qid], raw.get(qid)) for qid in questions}
                error = None
                break
            except JevError as e:
                error = str(e)
                log.info("Jev %s (attempt %d): %s", purpose or "ask", attempt, error)
        latency_ms = int((time.monotonic() - started) * 1000)
        if answers is not None:
            cost = cost or tokens * PRICE_PER_INPUT_TOKEN
            self._spend(cost)
        self._note(error)
        call = {"provider": self.cfg.endpoint, "model": self.cfg.model, "purpose": purpose, "question_ids": sorted(questions),
                "case_id": case_id, "asker": asker, "latency_ms": latency_ms, "cost_usd": round(cost, 8), "input_tokens": tokens,
                "ok": answers is not None, "error": error}
        for hook in [*ledger_hooks, *self.hooks]:
            try:
                hook(call)
            except Exception:  # noqa: BLE001 - the ledger must never cost a judgment
                log.exception("the model-call ledger failed on a Jev call")
        return answers

    async def ask_choice(self, question: str, options: dict[str, str], context: Any, **kw: Any) -> Answer | None:
        got = await self.ask({"q": choice(question, options)}, context, **kw)
        return got["q"] if got else None

    async def ask_score(self, question: str, context: Any, levels: list[str] | None = None, **kw: Any) -> Answer | None:
        """A score from 0 to 1. Without `levels`, five plain ones from "not at all" to "completely"."""
        levels = levels or ["Not at all", "Slightly", "Somewhat", "Mostly", "Completely"]
        got = await self.ask({"q": score(question, levels)}, context, **kw)
        return got["q"] if got else None

    async def ask_yes_no(self, question: str, context: Any, *, true: str | None = None, false: str | None = None,
                         **kw: Any) -> Answer | None:
        got = await self.ask({"q": noul(question, true=true, false=false)}, context, **kw)
        return got["q"] if got else None

    # ----- the wire -------------------------------------------------------------------

    async def _post(self, request: dict[str, Any]) -> dict[str, Any]:
        key = self.api_key()
        headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
        if self.cfg.endpoint == "typesafe":
            url = f"{(self.cfg.base_url or TYPESAFE_URL).rstrip('/')}/systemone"
            payload: dict[str, Any] = request
        else:
            url = f"{(self.cfg.base_url or OPENROUTER_URL).rstrip('/')}/chat/completions"
            headers["X-Title"] = "Athena"
            payload = {"model": request["model"], "messages": [{"role": "user", "content": json.dumps(
                {"state": request["state"], "questions": request["questions"]}, default=str)}],
                "response_format": {"type": "json_object"}, "usage": {"include": True}}
        try:
            async with httpx.AsyncClient(timeout=self.cfg.timeout_seconds, transport=self.transport) as http:
                r = await http.post(url, json=payload, headers=headers)
        except httpx.TimeoutException as e:
            raise JevError(f"timed out after {self.cfg.timeout_seconds:g}s") from e
        except httpx.HTTPError as e:
            raise JevError(f"couldn't reach Jev: {type(e).__name__}") from e
        if r.status_code >= 400:
            raise JevError(f"Jev answered HTTP {r.status_code}: {forget_known(r.text[:200])}")
        try:
            body = r.json()
        except ValueError as e:
            raise JevError("Jev's answer isn't JSON") from e
        if not isinstance(body, dict):
            raise JevError("Jev's answer isn't a JSON object")
        return body

    def _unwrap(self, body: dict[str, Any]) -> tuple[dict[str, Any], float, int]:
        """(answers by question id, cost in USD if the reply says, input tokens) from either endpoint's reply."""
        usage = body.get("usage") if isinstance(body.get("usage"), dict) else {}
        cost = _number(usage.get("cost"))
        tokens = int(_number(usage.get("input_tokens") or usage.get("prompt_tokens")))
        if "choices" in body:  # an OpenRouter chat completion: the typed answer is the message's content
            try:
                content = body["choices"][0]["message"]["content"]
                inner = json.loads(content) if isinstance(content, str) else content
            except (KeyError, IndexError, TypeError, ValueError) as e:
                raise JevError("Jev's chat completion has no JSON answer") from e
            body = inner if isinstance(inner, dict) else {}
        answers = body.get("answers")
        if not isinstance(answers, dict):
            raise JevError("Jev's answer has no `answers`")
        return answers, cost, tokens

    def _note(self, error: str | None) -> None:
        """The health marker: since when Jev has failed, or nothing while it works (written only on a change)."""
        marker = self.db.kv_get(NS, "health")
        if error is None:
            if marker:
                self.db.kv_set(NS, "health", None)
            return
        stamp = self.clock().isoformat() + "Z"
        self.db.kv_set(NS, "health", {"since": (marker or {}).get("since") or stamp, "last": stamp,
                                      "reason": forget_known(error)[:300]})

    def status(self) -> dict[str, Any]:
        """For /healthz and Settings → Health: {enabled, reachable, reason, since, spent_today, budget}. `reachable` is
        None until a call has been made or while Jev is off."""
        why = self.unavailable_reason()
        marker = self.db.kv_get(NS, "health") or {}
        reachable: bool | None = None if not self.enabled else (False if marker or why else True)
        return {"enabled": self.enabled, "reachable": reachable, "reason": why or marker.get("reason"),
                "since": marker.get("since"), "spent_today": round(self.spent_today(), 6),
                "budget": self.cfg.daily_budget_usd, "model": self.cfg.model, "endpoint": self.cfg.endpoint}


def parse_answer(question: dict[str, Any], got: Any) -> Answer:
    """Strict: an answer of the wrong type, an option or level that wasn't asked, or a probability outside 0 to 1 is
    an error, never a guess."""
    if not isinstance(got, dict):
        raise JevError("an answer is missing")
    kind = question["type"]
    if got.get("type") not in (None, kind):
        raise JevError(f"asked a {kind}, got a {got.get('type')}")
    if kind == "choice":
        options = list(question["criteria"])
        picked = got.get("choice")
        probs = _probs(got.get("probabilities"), options)
        if picked not in options:
            raise JevError(f"Jev chose {picked!r}, which wasn't an option")
        conf = _unit(got.get("confidence", probs.get(picked, 0.0)))
        return Answer(picked, conf, f"{picked} (p={probs.get(picked, conf):.2f})", probs, got)
    if kind == "score":
        levels = len(question["criteria"])
        raw = _number(got.get("score"), required=True)
        if not 0 <= raw <= levels - 1:
            raise JevError(f"score {raw} is outside 0..{levels - 1}")
        probs = _probs(got.get("probabilities"), [str(i) for i in range(levels)])
        value = raw / (levels - 1)
        return Answer(round(value, 4), _unit(got.get("confidence", 0.0)), f"score {raw:.2f} of {levels - 1}", probs, got)
    if kind == "noul":
        p = _unit(got.get("noul"), required=True)
        value = True if p > YES else (False if p < NO else None)
        words = {True: "yes", False: "no", None: "not settled"}[value]
        return Answer(value, round(abs(p - 0.5) * 2, 4), f"{words} (p={p:.2f})", {"true": p, "false": 1 - p}, got)
    raise JevError(f"unknown question type {kind!r}")


def _number(value: Any, *, required: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        if required:
            raise JevError(f"expected a number, got {value!r}")
        return 0.0
    if value != value or value in (float("inf"), float("-inf")):
        raise JevError("a number in the answer isn't finite")
    return float(value)


def _unit(value: Any, *, required: bool = True) -> float:
    v = _number(value, required=required)
    if not 0 <= v <= 1:
        raise JevError(f"{v} isn't a probability")
    return v


def _probs(value: Any, keys: list[str]) -> dict[str, float]:
    if value is None:
        return {}
    if not isinstance(value, dict) or any(k not in keys for k in value):
        raise JevError("probabilities name an option that wasn't asked")
    return {str(k): _unit(v) for k, v in value.items()}
