"""The ``harness`` engine: the Month 4 harness loop on a provider (DESIGN §4).

Runs core's ``run_loop`` in the job's workspace with a given ``Model``
(``AnthropicModel`` live, a scripted model for $0 replay), enforcing the
job's ``max_turns``, minutes and, on the api route, its USD cap.

Rules from the design:

- **API key only, never a plan token** (§4 engine table, "Plan terms"):
  a plan-route job is refused, and so is any environment holding
  ``CLAUDE_CODE_OAUTH_TOKEN`` (§2.4 [MN-3]: one credential per step).
  Raised as :class:`PlanTokenRefused` before anything runs.
- **Usage and list cost** come from the provider's reported usage priced
  by the dated table (§2.5), never from the harness's 4-chars estimate.
- **Provider stops** (§2.2 step 6): a :class:`ProviderError` ends the
  run with its stop (``throttled`` with ``reset_at``,
  ``budget_exceeded``, ``monthly_budget``, ``failed``).

Rules decided here (DESIGN is silent):

- **The USD cap** is checked on real usage before every model call: once
  ``list_usd`` so far reaches ``job.usd_cap`` the next call is refused
  and the run is ``budget_exceeded``. One call can pass the cap; the
  ledger reservation and the Console spend limit are the hard ceilings
  (§2.6 row 5: caps are advisory). The harness's own estimate-based USD
  limit is switched off so the two meters cannot disagree.
- **Limits from the job**: ``budget.max_turns = job.max_turns`` and
  ``budget.max_seconds = job.minutes * 60``. The context budget is
  lowered to the provider's ``max_prompt_tokens`` if that is smaller, so
  the harness compacts before the provider's 100K guard refuses.
- **Commands**: the job's check commands are added to the permission
  allow-list. The §2.4 protected paths that a harness glob can express
  (``.github/*``, ``.claude/*``, ``.mcp.json``, ``CLAUDE.md``,
  ``CLAUDE.local.md``, ``factory.toml``, ``*.lock``) are added to the
  protected list, as defence in depth; Verify's diff policy decides.
- **Statuses**: the harness's ``completed``, ``completed_unverified`` and
  ``checks_failing`` are ``done`` (the loop ended its own run; Verify
  decides). Every other harness stop (turns, tool calls, tokens,
  seconds, a stall, a question, no fit, the script ended) is
  ``stopped``.
- **The session log** goes to ``folder/session.jsonl``, outside the
  workspace, so it never lands in the patch.
"""

from __future__ import annotations

import os
import tempfile
from collections.abc import Mapping
from decimal import Decimal
from pathlib import Path
from typing import Any

from changeworks.core.harness.config import Settings
from changeworks.core.harness.loop import Run, Status, run_loop
from changeworks.core.harness.model import Model, Request, Turn
from changeworks.core.harness.session import SessionLog
from changeworks.engines.base import (
    EngineJob,
    EngineResult,
    EngineStatus,
    usage_delta,
)
from changeworks.engines.claude_code import (
    API_CREDENTIAL,
    PLAN_CREDENTIAL,
    implement_prompt,
)
from changeworks.providers.anthropic import ProviderError
from changeworks.state.ledger import Route
from changeworks.state.runs import Usage, list_usd

HARNESS_PROTECTED: tuple[str, ...] = (
    ".github/*",
    ".claude/*",
    ".mcp.json",
    "CLAUDE.md",
    "CLAUDE.local.md",
    "factory.toml",
    "*.lock",
)
DONE_STATUSES = frozenset(
    {Status.COMPLETED, Status.COMPLETED_UNVERIFIED, Status.CHECKS_FAILING}
)


class PlanTokenRefused(RuntimeError):
    """The harness is API-key only; it never runs on a plan token (§4)."""


class UsdCapReached(Exception):
    """The run's list cost reached the job's USD cap."""


class _Metered:
    """Wraps a model: counts its usage and refuses calls past the cap."""

    def __init__(
        self,
        model: Model,
        cap: Decimal | None,
        prices: Mapping[str, Any],
        model_id: str,
    ) -> None:
        self.model = model
        self.cap = cap
        self.prices = prices
        self.model_id = model_id
        self.start = _usage_of(model)

    @property
    def spent(self) -> Usage:
        return usage_delta(_usage_of(self.model), self.start)

    def cost(self) -> Decimal:
        return list_usd(self.spent, self.prices, self.model_id)

    def complete(self, request: Request) -> Turn:
        if self.cap is not None and self.cost() >= self.cap:
            raise UsdCapReached(f"list cost reached the ${self.cap} cap")
        return self.model.complete(request)


class HarnessEngine:
    """The Month 4 harness as an engine, API-key route only."""

    name = "harness"

    def __init__(
        self,
        model: Model,
        *,
        price_table: Mapping[str, Any],
        settings: Settings | None = None,
        env: Mapping[str, str] | None = None,
        folder: Path | None = None,
    ) -> None:
        self.model = model
        self.price_table = price_table
        self.settings = settings or Settings()
        self.env = env
        self.folder = folder

    def run(self, job: EngineJob) -> EngineResult:
        refuse_plan_token(job, os.environ if self.env is None else self.env)
        if job.model not in self.price_table["models"]:
            raise KeyError(f"no price for {job.model} in the price table")
        folder = Path(self.folder or tempfile.mkdtemp(prefix="harness-"))
        folder.mkdir(parents=True, exist_ok=True)
        log = folder / "session.jsonl"
        run = Run(folder.name, folder, borrowed=job.workspace)
        run.log = SessionLog(log)
        metered = _Metered(
            self.model, job.usd_cap, self.price_table, job.model
        )
        status: EngineStatus
        error_code = None
        reset = None
        try:
            run_loop(metered, implement_prompt(job), run, self._settings(job))
        except UsdCapReached as err:
            status, reason, error_code = "budget_exceeded", str(err), "usd_cap"
        except ProviderError as err:
            status, reason, error_code = err.stop, str(err), err.code
            reset = err.reset_at if err.stop == "throttled" else None
        else:
            status = "done" if run.status in DONE_STATUSES else "stopped"
            reason = f"{run.status}: {run.reason}"
            error_code = None if status == "done" else str(run.status)
        if run.status is None:
            run.record("engine_stopped", status=status, reason=reason)
        return EngineResult(
            engine=self.name,
            model=job.model,
            route=job.route,
            status=status,
            reason=reason,
            spec_hash=job.spec_hash,
            usage=metered.spent,
            list_usd=metered.cost(),
            reset_at=reset,
            error_code=error_code,
            turns=run.turns,
            final_text=run.final_text,
            transcript_path=str(log),
        )

    def _settings(self, job: EngineJob) -> Settings:
        base = self.settings
        budget = base.budget.model_copy(
            update={
                "max_turns": job.max_turns,
                "max_seconds": float(job.minutes * 60),
                "max_cost_usd": float("inf"),
            }
        )
        context = base.context
        guard = getattr(self.model, "max_prompt_tokens", None)
        if isinstance(guard, int) and guard < context.budget_tokens:
            context = context.model_copy(update={"budget_tokens": guard})
        policy = base.permissions
        allow = list(
            dict.fromkeys([*policy.allow_commands, *job.check_commands])
        )
        protected = list(
            dict.fromkeys([*policy.protected, *HARNESS_PROTECTED])
        )
        policy = policy.model_copy(
            update={"allow_commands": allow, "protected": protected}
        )
        return base.model_copy(
            update={
                "budget": budget,
                "context": context,
                "permissions": policy,
            }
        )


def refuse_plan_token(job: EngineJob, env: Mapping[str, str]) -> None:
    """Raise unless this is an api-route job with no plan token in sight."""
    if job.route is not Route.API:
        raise PlanTokenRefused("the harness runs on the api route only")
    if env.get(PLAN_CREDENTIAL):
        has_key = bool(env.get(API_CREDENTIAL))
        detail = "beside an API key" if has_key else "and no API key"
        raise PlanTokenRefused(
            f"{PLAN_CREDENTIAL} is set {detail}; the harness never runs "
            "with a plan token"
        )


def _usage_of(model: Model) -> Usage:
    usage = getattr(model, "usage", None)
    return usage if isinstance(usage, Usage) else Usage()
