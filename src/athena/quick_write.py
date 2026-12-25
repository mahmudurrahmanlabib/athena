"""One short piece of writing a person asked for: one call to a model, with no tools.

`write` runs on the AI a draft that person starts would run on (runtime.draft_ai): the team's when it can run now, else
their own, with their own sign-in only. The model can read nothing and do nothing but answer, so whatever a customer
wrote in the task can't make it act. The call is kept as an agent run and in the model-call ledger like every other.

It only returns text. Whether that text may be used, and where it goes, is the caller's to check: nothing here makes a
draft or sends anything. The caller marks customer text in `task` as untrusted; `system` holds fixed instructions only.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING, Any

from . import ai_connections, ledger, model_health
from .db import AgentRun
from .providers import BrainUnavailable, NullListener, Provider, RunRequest, RunResult, make_provider
from .redact import redact
from .tooling import ToolContext
from .verification import API_PROVIDERS, TEAM_CLI_PROVIDERS, _NoTools

if TYPE_CHECKING:
    from .runtime import Athena

log = logging.getLogger("athena.quick_write")

ORIGIN = "draft"  # work a person started, as runtime.draft_for records it
TIMEOUT = 90.0


class CannotWrite(RuntimeError):
    """Nothing was written. The message is one plain line for the person who asked."""


async def write(athena: Athena, *, case_id: str | None, person: str, system: str, task: str, purpose: str,
                timeout: float = TIMEOUT) -> str:
    """What the model answered to `task`, trimmed and never empty. `purpose` is the ledger's word for the call. Raises
    CannotWrite when no AI can run, or when the call failed, took too long or was cut off."""
    ctx = ToolContext(origin=ORIGIN, actor=f"athena (for {person})", operator=person, case_id=case_id,
                      extra={"purpose": purpose})
    try:
        model_id, env, _ = athena.draft_ai(person)
        if env is None:  # the team's AI: a short text goes to the model that rewords answers (model_router.py)
            model_id = athena._route(ctx, "adapt", case_id, current=model_id) or model_id
        provider = _sealed(athena, model_id, system, timeout)
    except BrainUnavailable as e:  # draft_ai names the button it was written for
        raise CannotWrite(str(e).replace("press Draft a reply again", "try again")) from e

    own = ai_connections.provider_of(model_id) if env is not None else None
    clean = redact(task)
    run = AgentRun(case_id=case_id, origin=ORIGIN, task=clean[:4000], model=((model_id or "") if own else provider.describe())[:160])
    with athena.db.session() as s:
        s.add(run)
    ctx.run_id = run.id
    result = RunResult(text="", stop_reason="end_turn", messages=[])
    req = RunRequest(task=clean, ctx=ctx, history=[], listener=NullListener(), permission=None, cancel=None, extra_tools=None,
                     env=env, ledger=ledger.ledger_for(athena.db, athena.config))
    started, error, outcome = time.monotonic(), "", "ok"
    try:
        await asyncio.wait_for(provider.run(req, result), timeout=timeout)
    except asyncio.CancelledError:
        error, outcome = "cancelled", "cancelled"
        raise
    except TimeoutError as e:
        error, outcome = f"timed out after {timeout:g} s", "error"
        raise CannotWrite("The AI took too long, so nothing was written. Try again.") from e
    except BrainUnavailable as e:
        error, outcome = f"{type(e).__name__}: {e}"[:500], "error"
        if own:  # their card in Connect your AI says so too
            raise CannotWrite(str(ai_connections.run_failed(athena, person, own, str(e)))) from e
        model_health.note_run(athena.db, provider.describe(), str(e))
        raise CannotWrite("The team's AI can't be reached right now, so nothing was written. Try again later.") from e
    except Exception as e:
        error, outcome = f"{type(e).__name__}: {e}"[:500], "error"
        log.warning("a short text for %s failed (%s)", case_id, type(e).__name__)
        raise CannotWrite("The AI stopped before it finished, so nothing was written. Try again.") from e
    finally:
        athena.brain._finish(run, result, error=error)
        athena.brain._note_run(provider, req, result, started, outcome)
    if not own:
        model_health.note_run(athena.db, provider.describe(), None)
    text = result.text.strip()
    if result.stop_reason != "end_turn" or not text:  # cut off at the length limit, refused, or empty
        raise CannotWrite("The AI gave no complete answer, so nothing was written. Try again.")
    return text


def _sealed(athena: Athena, model_id: str | None, system: str, timeout: float) -> Provider:
    """The model with no tools at all: an API model for one turn, or a CLI in the claim checker's sealed mode
    (providers/cli.py, `checker`). Made for this one call, because the instructions belong to the caller."""
    brain, config = athena.brain, athena.config
    mid = model_id or brain.default_id
    own = ai_connections.provider_of(mid) if ai_connections.is_personal(mid) else None
    if own:  # as Brain._personal builds it: their plan's own model
        model = config.model.model_copy(update={
            "id": mid, "label": ai_connections.label_for(own), "provider": own, "name": None, "base_url": None,
            "api_key_env": None, "cli_path": ai_connections.BINARIES[own]})
    else:
        model = brain.choices[mid]
        if model.provider not in (*API_PROVIDERS, *TEAM_CLI_PROVIDERS):
            raise BrainUnavailable("The team's AI can't write without tools.")
    cli = model.provider not in API_PROVIDERS
    changes: dict[str, Any] = {"max_turns": 1, **({"timeout_seconds": timeout} if cli else {})}
    client = brain._client if mid == brain.default_id and not cli else None  # an injected client (tests), as in Brain
    provider = make_provider(config.model_copy(update={"model": model.model_copy(update=changes)}), _NoTools(),  # type: ignore[arg-type]
                             system, client=client)
    if cli:
        provider.checker = True  # type: ignore[attr-defined]
        provider.effort = None  # type: ignore[attr-defined]
    if own:
        provider.personal = True  # type: ignore[attr-defined]
        provider.locate = lambda: ai_connections.binary(config, own)  # type: ignore[attr-defined]
    return provider
