"""The ``Reserve`` state: hold budget before anything runs.

DESIGN §2.2 step 3 [MJ-2], §2.6 row 5. Input: ``_keys("reserve")``.
Outcomes, as ``Reserved`` expects: ``ok`` (with ``route``), ``budget``
(any refusal: the state machine stops ``budget_exceeded``) or
``paused``.

Rules decided here (the design is silent):

- **Route.** The ``models`` parameter's ``route`` (``plan`` or ``api``;
  default ``plan``, the course's first route) picks the budget: one run
  against ``plan_runs_per_day``, or the task's USD cap against the day
  and month items. ``caps`` is the ``caps`` parameter (defaults: §2.6).
- **Amount on api** is the class budget's ``usd`` that triage
  snapshotted in ``META.policy`` (never above ``task_usd``), else
  ``task_usd``.
- **Reservation ID** is the execution name, so ``settle``'s idempotency
  marker is per item.
- **Idempotent.** An existing ``RUN#<execution>`` / ``RESERVATION``
  answers ``ok`` without reserving again. A crash between the
  transaction and that write would reserve twice on retry: the ledger
  errs on the side of spending less.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from decimal import Decimal
from typing import Any

from pydantic import ValidationError

from changeworks.lambdas import common
from changeworks.stages import (
    RESERVATION,
    ItemRef,
    get_fields,
    meta_for,
    outcome,
    replace,
)
from changeworks.state.ledger import BudgetExceeded, Caps, Route, reserve
from changeworks.state.table import TableLike


def route_of(params: Any) -> Route:
    """The billing route from ``models.route`` (default ``plan``)."""
    value = str(params.models().get("route", Route.PLAN.value))
    try:
        return Route(value)
    except ValueError as exc:
        raise common.ConfigError(f"models.route {value!r}") from exc


def caps_of(params: Any) -> Caps:
    raw = params.json("caps", {})
    try:
        return Caps.model_validate(raw)
    except ValidationError as exc:
        raise common.ConfigError("caps does not fit the caps shape") from exc


def run(
    event: dict[str, Any],
    *,
    table: TableLike,
    params: Any,
    now: Callable[[], datetime] = common.utc_now,
) -> dict[str, Any]:
    ref = ItemRef.from_event(event["item"])
    if common.killswitch(params).is_paused():
        return outcome("paused")
    held = get_fields(table, ref.run, RESERVATION)
    if held:
        return outcome("ok", route=str(held.get("route")))
    route = route_of(params)
    caps = caps_of(params)
    amount = None
    if route is Route.API:
        policy = meta_for(table, ref).get("policy") or {}
        usd = (policy.get("budget") or {}).get("usd")
        if usd is not None:
            amount = min(Decimal(str(usd)), caps.task_usd)
    when = now()
    try:
        reservation = reserve(
            table,
            route,
            when.strftime("%Y-%m-%d"),
            when.strftime("%Y-%m"),
            amount,
            caps=caps,
            reservation_id=ref.execution,
        )
    except BudgetExceeded as exc:
        return outcome("budget", reason=exc.reason[:200])
    replace(
        table,
        ref.run,
        RESERVATION,
        **reservation.model_dump(mode="json"),
        reserved_at=common.iso_now(lambda: when),
    )
    return outcome("ok", route=route.value)


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    result = run(event, table=common.table(), params=common.params())
    common.log("ledger", **common.stage_keys(event), outcome=result)
    return common.plain(result)
