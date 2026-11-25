"""What every engine takes and returns (DESIGN §4, §2.2 steps 5-6, §2.5).

``Engine.run(EngineJob) -> EngineResult``. Done is never the engine's
call (§4): status ``done`` only means the engine stopped by itself; the
same Verify and Review follow every engine.

Statuses, and where each comes from:

| Status            | Meaning                                              |
|-------------------|------------------------------------------------------|
| ``done``          | the engine ended its own run; Verify decides         |
| ``stopped``       | a limit or the engine's own loop ended the run       |
|                   | (max turns, minutes, a stall, a question, no fit)    |
| ``throttled``     | a rate or plan limit (§2.2 step 6): wait and rerun   |
| ``budget_exceeded`` | a USD cap or a self-set spend limit (400)          |
| ``monthly_budget``| the prepaid credit balance is too low                |
| ``failed``        | anything else                                        |

Rules decided here (DESIGN is silent):

- **Pydantic, frozen**, like ``state/runs.py``; usage is its ``Usage``.
- **The spec is hash-checked at the door.** ``EngineJob`` refuses a
  ``spec_hash`` that is not ``untrusted.spec_hash(spec_text)``, so an
  engine can only ever run the Gate-1-approved text (§2.2 step 5). The
  result echoes the hash so ``report`` can check it again.
- **Caps follow the route** (§2.6 row 5): the ``api`` route needs
  ``usd_cap``; the ``plan`` route must not have one (plan runs never
  touch the $ caps; they are counted as runs).
- **Pinned model.** ``model`` must be a full ``claude-...`` model id; an
  alias such as ``haiku`` would let the model change under a frozen
  bench (§4, "same model").
- **Check commands** (the Bash commands implement may run) are plain
  words: no shell operators, quotes, globs, parentheses or commas, so a
  ``Bash(<command> *)`` rule built from one cannot widen.
- ``reset_at`` is set only on ``throttled`` results.
- ``stopped`` is not ``budget_exceeded``: hitting ``max_turns`` or the
  minutes is an ordinary stop; only money limits are ``budget_exceeded``.
"""

from __future__ import annotations

import re
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, model_validator

from changeworks.state.ledger import Route
from changeworks.state.runs import Usage
from changeworks.untrusted import spec_hash as hash_spec

EngineStatus = Literal[
    "done",
    "stopped",
    "throttled",
    "budget_exceeded",
    "monthly_budget",
    "failed",
]

DEFAULT_CHECK_COMMANDS: tuple[str, ...] = (
    "uv run pytest",
    "uv run ruff check",
    "uv run ruff format",
)
"""The checks implement may run when a job names none (§3 readiness)."""

MODEL_ID = re.compile(r"^claude-[a-z0-9][a-z0-9.-]*$")
CHECK_COMMAND = re.compile(r"^[A-Za-z0-9_./=:@+-]+( [A-Za-z0-9_./=:@+-]+)*$")


class EngineJob(BaseModel):
    """One engine run: where, what (the approved spec), and its limits."""

    model_config = ConfigDict(frozen=True)

    workspace: Path
    spec_text: str = Field(min_length=1)
    spec_hash: str
    allowed_paths: tuple[str, ...] = ()
    max_turns: int = Field(ge=1)
    minutes: int = Field(ge=1)
    usd_cap: Decimal | None = Field(default=None, gt=0)
    model: str
    route: Route
    check_commands: tuple[str, ...] = DEFAULT_CHECK_COMMANDS

    @model_validator(mode="after")
    def _checked(self) -> EngineJob:
        if hash_spec(self.spec_text) != self.spec_hash:
            raise ValueError("spec text does not match its approved hash")
        if not MODEL_ID.fullmatch(self.model):
            raise ValueError(f"not a pinned model id: {self.model!r}")
        if self.route is Route.API and self.usd_cap is None:
            raise ValueError("the api route needs a usd_cap")
        if self.route is Route.PLAN and self.usd_cap is not None:
            raise ValueError("plan-route runs never carry a USD cap")
        for command in self.check_commands:
            if not CHECK_COMMAND.fullmatch(command):
                raise ValueError(f"not a plain check command: {command!r}")
        return self


class EngineResult(BaseModel):
    """What one engine run reports. A claim, never proof (§4)."""

    model_config = ConfigDict(frozen=True)

    engine: str = Field(min_length=1)
    model: str = Field(min_length=1)
    route: Route
    status: EngineStatus
    reason: str = ""
    spec_hash: str = ""
    usage: Usage = Usage()
    list_usd: Decimal = Field(default=Decimal(0), ge=0)
    reset_at: datetime | None = None
    error_code: str | None = None
    turns: int = Field(default=0, ge=0)
    final_text: str = ""
    structured_output: dict[str, Any] | None = None
    transcript: tuple[str, ...] = ()
    transcript_path: str | None = None

    @model_validator(mode="after")
    def _reset_only_when_throttled(self) -> EngineResult:
        if self.reset_at is not None and self.status != "throttled":
            raise ValueError("reset_at is set only on throttled results")
        return self


class Engine(Protocol):
    """Anything that can run an EngineJob (§4's engine table)."""

    name: str

    def run(self, job: EngineJob) -> EngineResult: ...


def add_usage(a: Usage, b: Usage) -> Usage:
    """The sum of two usages."""
    return Usage(
        input_tokens=a.input_tokens + b.input_tokens,
        output_tokens=a.output_tokens + b.output_tokens,
        cache_read_tokens=a.cache_read_tokens + b.cache_read_tokens,
        cache_write_tokens=a.cache_write_tokens + b.cache_write_tokens,
    )


def usage_delta(after: Usage, before: Usage) -> Usage:
    """What was spent between two cumulative readings."""
    return Usage(
        input_tokens=after.input_tokens - before.input_tokens,
        output_tokens=after.output_tokens - before.output_tokens,
        cache_read_tokens=after.cache_read_tokens - before.cache_read_tokens,
        cache_write_tokens=after.cache_write_tokens
        - before.cache_write_tokens,
    )
