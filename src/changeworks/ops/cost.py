"""`changeworks cost`: spend so far, by route, and AWS month to date.

DESIGN §2.6 row 5: "prints spend so far by route (``paid_usd``,
``list_usd``, runs, throttles, Actions minutes) and AWS month-to-date
from the Budget". Read-only. With nothing deployed it prints zeros and
says "nothing deployed", so a learner can run it on day one.

Rules decided here (the design is silent):

- **By route** (``plan`` or ``api``, from each execution's reservation):
  items (executions), runs (implement attempts: the unit of the plan's
  run budget, throttled reruns included), throttles, ``paid_usd`` and
  ``list_usd`` summed over the attempts (``RUN#`` ``ATTEMPT#n``), and
  Actions minutes as the jobs reported them, each job rounded up to a
  whole minute (*est.*: verify's container time is not reported, and
  GitHub's bill is the authority).
- **Ledger now**: today's run budget left (``LEDGER#runs``) and this
  month's and today's USD left (``LEDGER#usd``), when those periods have
  been opened; an unopened period is at its full cap.
- **AWS month to date** is the Budget's actual spend
  (``budgets:DescribeBudget``). The stack's budget has no fixed name,
  so without ``--budget NAME`` the monthly COST budgets are listed
  (``DescribeBudgets``) and the one named like the factory, else the
  only one, is used. No budget is "no Budget found", never an error.
- Times are UTC, like the ledger's days and months.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from changeworks.ops.deployed import NOTHING
from changeworks.ops.records import group, job_minutes, money, throttles
from changeworks.state.ledger import RUNS_PK, USD_PK, day_key, month_key

ROUTES = ("plan", "api")


@dataclass
class RouteSpend:
    route: str
    items: int = 0
    runs: int = 0
    throttles: int = 0
    paid_usd: Decimal = Decimal(0)
    list_usd: Decimal = Decimal(0)
    minutes: int = 0


@dataclass
class MonthToDate:
    name: str
    actual: Decimal
    limit: Decimal | None
    unit: str = "USD"


@dataclass
class CostReport:
    deployed: bool
    routes: dict[str, RouteSpend] = field(default_factory=dict)
    ledger: dict[str, Decimal] = field(default_factory=dict)
    aws: MonthToDate | None = None
    aws_note: str = ""


def spend_by_route(items: Iterable[dict[str, Any]]) -> dict[str, RouteSpend]:
    """Totals per route from a table scan (both routes always shown)."""
    out = {name: RouteSpend(name) for name in ROUTES}
    for run in group(items):
        route = run.route()
        if route == "none":
            continue  # stopped before it reserved anything: no spend
        spend = out.setdefault(route, RouteSpend(route))
        attempts = run.rows("ATTEMPT")
        spend.items += 1
        spend.runs += len(attempts)
        spend.throttles += throttles(run)
        spend.paid_usd += sum(
            (money(a.get("paid_usd")) for a in attempts), Decimal(0)
        )
        spend.list_usd += sum(
            (money(a.get("list_usd")) for a in attempts), Decimal(0)
        )
        spend.minutes += job_minutes(run)
    return out


def ledger_now(
    items: Iterable[dict[str, Any]], now: datetime
) -> dict[str, Decimal]:
    """What is left today and this month, for the periods opened."""
    wanted = {
        (RUNS_PK, day_key(now.strftime("%Y-%m-%d"))): "plan runs left today",
        (USD_PK, day_key(now.strftime("%Y-%m-%d"))): "api USD left today",
        (USD_PK, month_key(now.strftime("%Y-%m"))): "api USD left this month",
    }
    found = {}
    for row in items:
        name = wanted.get((row.get("pk"), row.get("sk")))
        if name is not None and "remaining" in row:
            found[name] = money(row["remaining"])
    return found


#: The guard stack's Budget name (``infra/stack.py`` ``BUDGET_NAME``).
BUDGET_NAME = "changeworks-monthly"


def aws_month_to_date(
    budgets: Any, account: str, name: str | None = None
) -> tuple[MonthToDate | None, str]:
    """The Budget's actual spend this month, or ``(None, why)``."""
    try:
        found = []
        try:
            found = [
                budgets.describe_budget(
                    AccountId=account, BudgetName=name or BUDGET_NAME
                )["Budget"]
            ]
        except budgets.exceptions.NotFoundException:
            if name:
                raise
        if not found:
            found = [
                b
                for b in budgets.describe_budgets(AccountId=account).get(
                    "Budgets", []
                )
                if b.get("BudgetType") == "COST"
                and b.get("TimeUnit") == "MONTHLY"
            ]
    except budgets.exceptions.NotFoundException:
        return None, "no Budget found"
    if not found:
        return None, "no Budget found"
    ours = [b for b in found if "changeworks" in b["BudgetName"].lower()]
    budget = (ours or found)[0]
    spend = (budget.get("CalculatedSpend") or {}).get("ActualSpend") or {}
    limit = budget.get("BudgetLimit") or {}
    note = ""
    if len(ours or found) > 1:
        note = f"{len(ours or found)} monthly COST budgets; showing one"
    return (
        MonthToDate(
            name=budget["BudgetName"],
            actual=money(spend.get("Amount")),
            limit=money(limit["Amount"]) if limit.get("Amount") else None,
            unit=str(spend.get("Unit") or "USD"),
        ),
        note,
    )


def cost(
    session: Any,
    table: Any,
    *,
    budget_name: str | None = None,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> CostReport:
    """The whole report; ``table`` is None when nothing is deployed."""
    items = table.scan() if table is not None else []
    report = CostReport(
        deployed=table is not None,
        routes=spend_by_route(items),
        ledger=ledger_now(items, now()),
    )
    try:
        account = session.client("sts").get_caller_identity()["Account"]
        report.aws, report.aws_note = aws_month_to_date(
            session.client("budgets"), account, budget_name
        )
    except Exception as exc:  # noqa: BLE001 - shown, never fatal
        report.aws_note = f"Budget not readable ({type(exc).__name__})"
    return report


def render(report: CostReport) -> str:
    lines = ["cost so far (UTC)"]
    if not report.deployed:
        lines.append(f"  {NOTHING}: no table, so no runs and no spend")
    header = (
        f"  {'route':<6} {'items':>5} {'runs':>5} {'throttles':>9} "
        f"{'paid_usd':>10} {'list_usd':>10} {'minutes':>8}"
    )
    lines.append(header)
    for spend in report.routes.values():
        lines.append(
            f"  {spend.route:<6} {spend.items:>5} {spend.runs:>5} "
            f"{spend.throttles:>9} {spend.paid_usd:>10.4f} "
            f"{spend.list_usd:>10.4f} {spend.minutes:>8}"
        )
    lines.append(
        "  minutes: Actions minutes the jobs reported, est.; GitHub's "
        "bill is the authority"
    )
    for name, value in report.ledger.items():
        lines.append(f"  {name}: {value}")
    if report.aws is not None:
        limit = (
            f" of {report.aws.limit:.2f}"
            if report.aws.limit is not None
            else ""
        )
        lines.append(
            f"  AWS month to date: {report.aws.actual:.2f}{limit} "
            f"{report.aws.unit} (Budget {report.aws.name})"
        )
        if report.aws_note:
            lines.append(f"  note: {report.aws_note}")
    elif not report.deployed:
        lines.append(f"  AWS month to date: 0.00 USD ({NOTHING})")
    else:
        why = report.aws_note or "no Budget found"
        lines.append(f"  AWS month to date: unknown ({why})")
    return "\n".join(lines)
