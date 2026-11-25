"""Run records with §2.5's results labels (DESIGN §2.5 "Results labelling").

Every ``RUN#`` records ``engine``, ``model``, ``provider``, ``billing_mode``
(``subscription`` | ``api``), ``usage``, ``paid_usd`` (marginal: $0 on a
plan) and ``list_usd`` (the list-price equivalent from ``usage`` and the
dated price table, never Claude Code's ``total_cost_usd``).

Rules decided here (DESIGN is silent):

- **Price table shape.** ``{"as_of": "YYYY-MM-DD", "models": {model_id:
  {"input": p, "output": p, "cache_read": p, "cache_write": p}}}``, prices
  in USD per million tokens (str, int or Decimal; never float).
  ``cache_write`` is optional; if a run has cache-write tokens and the
  model has no ``cache_write`` price, ``list_usd`` refuses rather than
  guess. An unknown model also refuses (``KeyError``).
- **Token fields** follow the Messages API: ``input_tokens`` excludes
  cached tokens, which are counted in ``cache_read_tokens`` and
  ``cache_write_tokens``. Long-context surcharges (Haiku 5.5 above 100K
  prompt tokens) are not modelled: usage is summed per run, and the
  harness compacts at ~80K.
- ``list_usd`` is rounded to $0.000001 (half-up).
- **paid_usd.** Always 0 on ``subscription`` (a validator refuses any
  other value). On ``api``, :meth:`RunRecord.from_usage` defaults it to
  ``list_usd``; pass the real marginal figure when it differs (for
  example $0 inside a plan's included API credits).
- ``billing_mode`` ``subscription`` is the ledger's ``plan`` route and
  ``api`` is ``api``; :func:`billing_mode_for` maps one to the other.
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from changeworks.state.ledger import Route
from changeworks.state.table import to_decimal

BillingMode = Literal["subscription", "api"]
MTOK = Decimal(1_000_000)
USD_PLACES = Decimal("0.000001")


class Usage(BaseModel):
    """Engine-reported token usage for one run."""

    model_config = ConfigDict(frozen=True)

    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    cache_read_tokens: int = Field(default=0, ge=0)
    cache_write_tokens: int = Field(default=0, ge=0)


class RunRecord(BaseModel):
    """One ``RUN#`` item's labels: who ran it, how it was paid, and cost."""

    model_config = ConfigDict(frozen=True)

    run_id: str
    stage: str
    engine: str = Field(min_length=1)
    model: str = Field(min_length=1)
    provider: str = Field(min_length=1)
    billing_mode: BillingMode
    usage: Usage
    paid_usd: Decimal = Field(ge=0)
    list_usd: Decimal = Field(ge=0)
    price_table_as_of: str | None = None

    @model_validator(mode="after")
    def _subscription_is_free(self) -> RunRecord:
        if self.billing_mode == "subscription" and self.paid_usd != 0:
            raise ValueError("paid_usd is 0 on the subscription route")
        return self

    @classmethod
    def from_usage(
        cls,
        *,
        run_id: str,
        stage: str,
        engine: str,
        model: str,
        provider: str,
        billing_mode: BillingMode,
        usage: Usage,
        price_table: Mapping[str, Any],
        paid_usd: Decimal | int | str | None = None,
    ) -> RunRecord:
        """Build a record, pricing ``list_usd`` from the dated table."""
        listed = list_usd(usage, price_table, model)
        if billing_mode == "subscription":
            paid = Decimal(0) if paid_usd is None else to_decimal(paid_usd)
        else:
            paid = listed if paid_usd is None else to_decimal(paid_usd)
        return cls(
            run_id=run_id,
            stage=stage,
            engine=engine,
            model=model,
            provider=provider,
            billing_mode=billing_mode,
            usage=usage,
            paid_usd=paid,
            list_usd=listed,
            price_table_as_of=price_table.get("as_of"),
        )


def list_usd(
    usage: Usage, price_table: Mapping[str, Any], model: str
) -> Decimal:
    """List-price equivalent of ``usage`` for ``model``, in USD."""
    prices = price_table["models"][model]
    total = (
        usage.input_tokens * to_decimal(prices["input"])
        + usage.output_tokens * to_decimal(prices["output"])
        + usage.cache_read_tokens * to_decimal(prices["cache_read"])
    )
    if usage.cache_write_tokens:
        if "cache_write" not in prices:
            raise KeyError(f"no cache_write price for {model}")
        total += usage.cache_write_tokens * to_decimal(prices["cache_write"])
    return (total / MTOK).quantize(USD_PLACES, rounding=ROUND_HALF_UP)


def billing_mode_for(route: Route) -> BillingMode:
    """The ledger route's billing label: ``plan`` is ``subscription``."""
    return "subscription" if Route(route) is Route.PLAN else "api"
