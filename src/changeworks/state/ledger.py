"""The spend ledger: reserve before a run, settle after (DESIGN §2.2, §2.6).

Two routes, two budgets that never mix:

- ``api``: USD caps on ``paid_usd``. A reservation is one transaction over
  the day and month USD items, each ``SET remaining = remaining - :r`` with
  ``remaining >= :r``; ``:r`` is the task's USD cap.
- ``plan``: a run budget. A reservation is one run against the
  runs-per-day item. Plan-route runs never touch the USD items.

Rules decided here (DESIGN is silent):

- **Keys.** USD items are ``pk="LEDGER#usd"`` with ``sk="DAY#YYYY-MM-DD"``
  or ``sk="MONTH#YYYY-MM"``; the run item is ``pk="LEDGER#runs"`` with
  ``sk="DAY#YYYY-MM-DD"``. Day and month are UTC; the caller supplies
  them, and the day must fall in the month.
- **No monthly run budget.** §2.6 names runs per day only, so the plan
  transaction covers the day item alone; monthly runs are reported by
  ``changeworks cost``, never enforced.
- **Turns and minutes** (``plan_turns``, ``plan_minutes``) are per-run
  limits handed to the engine (``--max-turns``, job timeout); they are not
  ledger items.
- **Missing period = fresh period.** ``reserve`` first opens the day and
  month items with a conditional put (only if absent), so the first run of
  a period starts from the full cap; an existing item is never reset.
- **Task cap.** On ``api`` the amount defaults to ``task_usd``; an amount
  above it is ``budget_exceeded`` before any write. On ``plan`` the amount
  is always one run.
- **Refusal is an exception.** :class:`BudgetExceeded` (stop
  ``budget_exceeded``) so the Lambda fails with a typed error that the
  state machine's ``Catch`` maps to the stop. Nothing is written.
- **Settle refunds ``reserved - actual``**, never more than was reserved.
  If ``actual`` exceeds the reservation (engine-reported usage overran),
  the overage is debited without a condition, so ``remaining`` may go
  negative and later reservations in that period are refused.
- **Settle is idempotent.** It first writes a ``LEDGER#settled`` marker
  for the reservation id (conditional put), then adjusts. A retried settle
  is a no-op; a crash between the two loses the refund, which errs on the
  side of spending less.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict

from changeworks.state.table import (
    IF_ABSENT,
    ConditionFailed,
    Decrement,
    TableLike,
    to_decimal,
)

USD_PK = "LEDGER#usd"
RUNS_PK = "LEDGER#runs"
SETTLED_PK = "LEDGER#settled"
STOP_BUDGET_EXCEEDED = "budget_exceeded"

_DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_MONTH = re.compile(r"^\d{4}-\d{2}$")


class Route(StrEnum):
    """How a run is paid for: per token (``api``) or by the plan."""

    API = "api"
    PLAN = "plan"


class Caps(BaseModel):
    """§2.6 row 5. USD caps apply to ``paid_usd`` on the ``api`` route."""

    model_config = ConfigDict(frozen=True)

    task_usd: Decimal = Decimal("0.25")
    day_usd: Decimal = Decimal(2)
    month_usd: Decimal = Decimal(5)
    plan_runs_per_day: int = 40
    plan_turns: int = 40
    plan_minutes: int = 30


DEFAULT_CAPS = Caps()


class BudgetExceeded(Exception):
    """A reservation would pass a cap; the item stops ``budget_exceeded``."""

    stop = STOP_BUDGET_EXCEEDED

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class Reservation(BaseModel):
    """What was held, and where, so ``settle`` can refund it."""

    model_config = ConfigDict(frozen=True)

    id: str
    route: Route
    day: str
    month: str
    amount: Decimal
    keys: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class Settlement:
    """Result of ``settle``. ``duplicate`` means it was already settled."""

    refunded: Decimal
    overage: Decimal
    duplicate: bool = False


def day_key(day: str) -> str:
    return f"DAY#{day}"


def month_key(month: str) -> str:
    return f"MONTH#{month}"


def open_period(
    table: TableLike,
    route: Route,
    period: Literal["day", "month"],
    key: str,
    caps: Caps = DEFAULT_CAPS,
) -> bool:
    """Create a day or month item at its starting cap, if absent.

    ``key`` is ``YYYY-MM-DD`` for a day, ``YYYY-MM`` for a month. Returns
    True if the item was created, False if it already existed (it is never
    reset). The plan route has no month item.
    """
    route = Route(route)
    if period == "day":
        _check(_DAY, key, "day")
        sk = day_key(key)
    elif period == "month":
        _check(_MONTH, key, "month")
        sk = month_key(key)
    else:
        raise ValueError(f"unknown period: {period!r}")
    if route is Route.API:
        pk = USD_PK
        start = caps.day_usd if period == "day" else caps.month_usd
    else:
        if period == "month":
            raise ValueError("the plan route has no monthly run budget")
        pk, start = RUNS_PK, Decimal(caps.plan_runs_per_day)
    item = {"pk": pk, "sk": sk, "remaining": start, "limit": start}
    try:
        table.put(item, condition=IF_ABSENT)
    except ConditionFailed:
        return False
    return True


def reserve(
    table: TableLike,
    route: Route,
    day: str,
    month: str,
    amount: Decimal | int | str | None = None,
    *,
    caps: Caps = DEFAULT_CAPS,
    reservation_id: str | None = None,
) -> Reservation:
    """Hold budget for one run, all-or-nothing, or raise BudgetExceeded.

    ``api``: ``amount`` is the task's USD cap (default ``caps.task_usd``),
    held on the day and month USD items in one transaction. ``plan``: one
    run held on the day's run item; ``amount`` must be omitted or 1.
    """
    route = Route(route)
    _check(_DAY, day, "day")
    _check(_MONTH, month, "month")
    if not day.startswith(month + "-"):
        raise ValueError(f"day {day} is not in month {month}")
    if route is Route.API:
        held = caps.task_usd if amount is None else to_decimal(amount)
        if held <= 0:
            raise ValueError("a reservation must be positive")
        if held > caps.task_usd:
            raise BudgetExceeded(
                f"task amount {held} is above the task cap {caps.task_usd}"
            )
        open_period(table, route, "day", day, caps)
        open_period(table, route, "month", month, caps)
        keys = ((USD_PK, day_key(day)), (USD_PK, month_key(month)))
    else:
        held = Decimal(1) if amount is None else to_decimal(amount)
        if held != 1:
            raise ValueError("a plan-route reservation is exactly one run")
        open_period(table, route, "day", day, caps)
        keys = ((RUNS_PK, day_key(day)),)
    try:
        table.transact([Decrement(pk, sk, held) for pk, sk in keys])
    except ConditionFailed as exc:
        failed = keys[exc.index] if exc.index is not None else None
        raise BudgetExceeded(
            f"{route.value} reservation of {held} refused at {failed}"
        ) from exc
    return Reservation(
        id=reservation_id or uuid.uuid4().hex,
        route=route,
        day=day,
        month=month,
        amount=held,
        keys=keys,
    )


def settle(
    table: TableLike,
    reservation: Reservation,
    actual: Decimal | int | str,
) -> Settlement:
    """Refund ``reserved - actual`` (never more than reserved).

    ``actual`` is ``paid_usd`` on ``api`` and runs used (0 or 1) on
    ``plan``. An overrun is debited unconditionally. Idempotent per
    reservation id.
    """
    used = to_decimal(actual)
    if used < 0:
        raise ValueError("actual usage cannot be negative")
    try:
        table.put(
            {
                "pk": SETTLED_PK,
                "sk": reservation.id,
                "actual": used,
                "reserved": reservation.amount,
            },
            condition=IF_ABSENT,
        )
    except ConditionFailed:
        return Settlement(Decimal(0), Decimal(0), duplicate=True)
    refund = max(Decimal(0), reservation.amount - used)
    overage = max(Decimal(0), used - reservation.amount)
    delta = overage - refund  # negative: refund; positive: extra debit
    if delta:
        table.transact(
            [
                Decrement(pk, sk, delta, conditional=False)
                for pk, sk in reservation.keys
            ]
        )
    return Settlement(refunded=refund, overage=overage)


def remaining(table: TableLike, pk: str, sk: str) -> Decimal | None:
    """The ``remaining`` of a ledger item, or None if it does not exist."""
    item = table.get(pk, sk)
    return None if item is None else to_decimal(item["remaining"])


def _check(pattern: re.Pattern[str], value: str, what: str) -> None:
    if not isinstance(value, str) or not pattern.match(value):
        raise ValueError(f"bad {what}: {value!r}")
    # Also a real calendar date (rejects 2026-13-40).
    date.fromisoformat(value if what == "day" else value + "-01")
