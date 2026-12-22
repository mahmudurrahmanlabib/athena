"""The model-call ledger (sprint task D, issue #97): one row in `model_calls` for every call to a model, with its tokens,
cost, latency and purpose, so a case can show what it cost and the team can see where the money goes.

Off until `features: {model_ledger: true}`. With the flag off nothing is written and the case trace is not offered.

Who writes rows:
- The API providers (providers/anthropic.py, providers/openai_compat.py: OpenRouter, OpenAI and compatible servers) write
  one row per request to the model, through `RunRequest.ledger`, which Brain.run and the draft checker set.
  OpenRouter's reply carries its own cost (`usage.cost`); every other cost comes from the price table (`price_for`).
- A run on a CLI model (Claude Code, Codex, Antigravity) can't see its calls, so Brain.run writes one row for the run.
- Jev: Athena registers a hook on its Jev client (runtime.py), so every Jev ask writes one row with purpose `jev`.

The contract other code calls (keyword-only; it never raises, a failure is logged and the call goes on):

    record_model_call(athena_or_db, *, case_id=None, run_id=None, provider, model, purpose, question_id=None,
                      input_tokens=0, output_tokens=0, cache_read_tokens=0, cost_usd=None, latency_ms=None,
                      outcome="ok", asker=None) -> str | None

- `athena_or_db`: an Athena (nothing is written while features.model_ledger is off) or a Database (the caller checks).
- `purpose`: jev | draft | triage | check | ask | holding, or another short word (eval, onboarding, ...).
- `cost_usd`: None when the price isn't known; `cost_of(config, model, ...)` prices tokens from the table.
- `asker`: who asked, for a chat (asker_of); None for Athena's own work. `asker_cost(db, asker)` is their day so far.
- `outcome`: ok | error | cancelled. Returns the row id, or None when nothing was written.

Reading it back: `case_cost(db, case_id)` (one case's total) and `spend(db, since=..., by="day"|"model"|"purpose"|
"provider"|"product"|"asker")` (totals for a period, for metrics). trace.py builds a case's timeline from it.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, select

from .db import Case, now
from .db_ledger import ModelCall

if TYPE_CHECKING:
    from .config import Config, ModelPrice
    from .db import Database
    from .tooling import ToolContext

log = logging.getLogger("athena.ledger")

FEATURE = "model_ledger"

# US dollars per million tokens: (input, output, cache read). A cache write costs 1.25 times the input price.
# Anthropic's list prices; `prices:` in athena.yaml wins over this table for any model it names.
PRICES: dict[str, tuple[float, float, float]] = {
    "claude-fable-5-2": (8.00, 40.00, 0.20),
    "claude-fable-5-1": (10.00, 50.00, 1.00),
    "claude-fable-5": (10.00, 50.00, 1.00),
    "claude-opus-5-5": (4.00, 20.00, 0.20),
    "claude-opus-5": (5.00, 25.00, 0.50),
    "claude-opus-4-8": (5.00, 25.00, 0.50),
    "claude-opus-4-7": (5.00, 25.00, 0.50),
    "claude-opus-4-6": (5.00, 25.00, 0.50),
    "claude-sonnet-5-5": (2.00, 10.00, 0.10),
    "claude-sonnet-5": (2.00, 10.00, 0.20),
    "claude-sonnet-4-6": (3.00, 15.00, 0.30),
    "claude-sonnet-4-5": (3.00, 15.00, 0.30),
    "claude-haiku-5-5": (0.10, 0.50, 0.01),
    "claude-haiku-4-5": (1.00, 5.00, 0.10),
}
CACHE_WRITE = 1.25

# Run origins (ToolContext.origin) and the purpose their model calls are recorded under.
PURPOSE_BY_ORIGIN = {"proactive": "draft", "draft": "draft", "verify": "check", "web": "ask", "acp": "ask", "cli": "ask",
                     "slack": "ask", "mattermost": "ask", "mcp": "ask", "voice": "ask", "chat": "ask"}


def enabled(config: Config) -> bool:
    return config.feature(FEATURE)


def purpose_for(ctx: ToolContext | None) -> str:
    """The purpose a run's calls are recorded under: ctx.extra["purpose"] when the caller says (holding, triage, ...),
    else one read from the run's origin."""
    if ctx is None:
        return ""
    said = ctx.extra.get("purpose") if isinstance(ctx.extra, dict) else None
    if isinstance(said, str) and said:
        return said[:32]
    return PURPOSE_BY_ORIGIN.get(ctx.origin, ctx.origin or "")[:32]


def asker_of(ctx: ToolContext | None) -> str | None:
    """Whose ask a run is: ctx.extra["asker"] when the caller says (a chat user Athena doesn't know), else the person
    chatting. None for work nobody asked for in a chat (background runs, drafts, claim checks)."""
    if ctx is None or PURPOSE_BY_ORIGIN.get(ctx.origin) != "ask":
        return None
    return str(ctx.extra.get("asker") or ctx.operator or "")[:100] or None


def _key(model: str) -> str:
    """A model id as the price table writes it: no provider prefix (anthropic/...), dashes for dots, lower case."""
    name = (model or "").strip().lower().lstrip("~")
    name = name.rsplit("/", 1)[-1].split(":", 1)[0]
    return name.replace(".", "-")


def price_for(config: Config | None, model: str) -> ModelPrice | None:
    """The price of a model: `prices:` in athena.yaml first, then Athena's table. A dated id (claude-haiku-4-5-2025...)
    takes the longest entry it starts with. None when neither knows the model."""
    from .config import ModelPrice

    own = dict(config.prices) if config is not None else {}
    table: dict[str, ModelPrice] = {k: ModelPrice(input=i, output=o, cache_read=c) for k, (i, o, c) in PRICES.items()}
    table.update({_key(k): v for k, v in own.items()})
    if model in own:
        return own[model]
    key = _key(model)
    if not key:
        return None
    if key in table:
        return table[key]
    best = max((k for k in table if key.startswith(k + "-")), key=len, default=None)
    return table[best] if best else None


def cost_of(config: Config | None, model: str, *, input_tokens: int = 0, output_tokens: int = 0, cache_read_tokens: int = 0,
            cache_write_tokens: int = 0) -> float | None:
    """US dollars for one call. `input_tokens` counts every input token, cache reads and writes included."""
    price = price_for(config, model)
    if price is None:
        return None
    plain = max(0, input_tokens - cache_read_tokens - cache_write_tokens)
    read = price.cache_read if price.cache_read is not None else price.input / 10
    write = price.cache_write if price.cache_write is not None else price.input * CACHE_WRITE
    usd = (plain * price.input + cache_read_tokens * read + cache_write_tokens * write + output_tokens * price.output) / 1_000_000
    return round(usd, 8)


def record_model_call(athena_or_db: Any, *, case_id: str | None = None, run_id: str | None = None, provider: str, model: str,
                      purpose: str, question_id: str | None = None, input_tokens: int = 0, output_tokens: int = 0,
                      cache_read_tokens: int = 0, cost_usd: float | None = None, latency_ms: int | None = None,
                      outcome: str = "ok", asker: str | None = None) -> str | None:
    """Write one ledger row. Never raises: the ledger must never cost a reply or a judgment."""
    try:
        db = athena_or_db
        if hasattr(athena_or_db, "config") and hasattr(athena_or_db, "db"):
            if not enabled(athena_or_db.config):
                return None
            db = athena_or_db.db
        row = ModelCall(case_id=case_id, run_id=run_id, provider=(provider or "")[:40], model=(model or "")[:160],
                        purpose=(purpose or "")[:32], question_id=question_id[:200] if question_id else None,
                        input_tokens=max(0, int(input_tokens or 0)), output_tokens=max(0, int(output_tokens or 0)),
                        cache_read_tokens=max(0, int(cache_read_tokens or 0)),
                        cost_usd=None if cost_usd is None else round(float(cost_usd), 8),
                        latency_ms=None if latency_ms is None else max(0, int(latency_ms)), outcome=(outcome or "ok")[:16],
                        asker=asker[:100] if asker else None)
        with db.session() as s:
            s.add(row)
        return row.id
    except Exception:  # noqa: BLE001 - see the docstring
        log.exception("the model-call ledger couldn't record a %s call", provider)
        return None


def ledger_for(athena_or_db: Any, config: Config, *, asker: str | None = None) -> Any:
    """The callable a RunRequest carries (RunRequest.ledger), or None while the ledger is off. `asker` goes on each row."""
    if not enabled(config):
        return None

    def write(**kw: Any) -> str | None:
        return record_model_call(athena_or_db, **{"asker": asker, **kw})

    return write


def jev_hook(db: Database, config: Config) -> Any:
    """The hook Athena puts on its Jev client: each Jev ask becomes one row with purpose `jev`. The caller's own purpose
    (triage, cli, ...) leads the question id, so a trace can tell a sort from another judgment."""

    def hook(call: dict[str, Any]) -> None:
        if not enabled(config):
            return
        ids = ",".join(str(q) for q in call.get("question_ids") or [])
        asked = str(call.get("purpose") or "")
        record_model_call(db, case_id=call.get("case_id"), provider=str(call.get("provider") or "jev"),
                          model=str(call.get("model") or ""), purpose="jev",
                          question_id=f"{asked}:{ids}" if asked else (ids or None), input_tokens=int(call.get("input_tokens") or 0),
                          cost_usd=call.get("cost_usd"),
                          latency_ms=call.get("latency_ms"), outcome="ok" if call.get("ok") else "error",
                          asker=call.get("asker"))

    return hook


# ----- reading it back ----------------------------------------------------------------------------------------------------


def totals(rows: list[Any]) -> dict[str, Any]:
    priced = [r for r in rows if r.cost_usd is not None]
    return {"calls": len(rows), "cost_usd": round(sum(r.cost_usd for r in priced), 6),
            "input_tokens": sum(r.input_tokens or 0 for r in rows), "output_tokens": sum(r.output_tokens or 0 for r in rows),
            "unpriced": len(rows) - len(priced)}


def case_cost(db: Database, case_id: str) -> dict[str, Any]:
    """One case's model calls: {calls, cost_usd, input_tokens, output_tokens, unpriced}. `unpriced` counts calls whose
    price isn't known, so a total that leaves some out says so."""
    with db.session() as s:
        rows = list(s.scalars(select(ModelCall).where(ModelCall.case_id == case_id)))
    return totals(rows)


def asker_cost(db: Database, asker: str, *, since: datetime | None = None) -> float:
    """What one person's asks have cost since `since` (default: today, UTC, as Jev's budget counts), in US dollars. A call
    whose price isn't known counts as nothing, so a model without a price needs one in `prices:` to be bounded."""
    since = since or now().replace(hour=0, minute=0, second=0, microsecond=0)
    with db.session() as s:
        total = s.scalar(select(func.sum(ModelCall.cost_usd)).where(ModelCall.asker == asker, ModelCall.created_at >= since))
    return round(float(total or 0.0), 6)


GROUPS = ("day", "model", "purpose", "provider", "product", "asker")


def spend(db: Database, *, since: datetime, until: datetime | None = None, by: str = "day",
          product_ids: set[str | None] | None = None) -> list[dict[str, Any]]:
    """Totals of model calls made since `since` (and before `until`), grouped `by` day (YYYY-MM-DD, UTC), model,
    purpose, provider, asker (None: Athena's own work) or product (the case's products.id; None for calls on no case).
    `product_ids` keeps only calls on cases of those products (None in it: calls on no product). Each entry: {key, calls,
    cost_usd, input_tokens, output_tokens, unpriced}, largest cost first (by day: oldest first)."""
    if by not in GROUPS:
        raise ValueError(f"group by one of: {', '.join(GROUPS)}")
    stmt = (select(ModelCall, Case.product_id).outerjoin(Case, Case.id == ModelCall.case_id)
            .where(ModelCall.created_at >= since))
    if until is not None:
        stmt = stmt.where(ModelCall.created_at < until)
    groups: dict[Any, list[Any]] = defaultdict(list)
    with db.session() as s:
        for row, product_id in s.execute(stmt):
            if product_ids is not None and product_id not in product_ids:
                continue
            key = row.created_at.date().isoformat() if by == "day" else (product_id if by == "product" else getattr(row, by))
            groups[key].append(row)
    out = [{"key": key, **totals(rows)} for key, rows in groups.items()]
    if by == "day":
        return sorted(out, key=lambda e: e["key"])
    return sorted(out, key=lambda e: (-e["cost_usd"], -e["calls"], str(e["key"])))
