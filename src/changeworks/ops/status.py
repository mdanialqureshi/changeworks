"""`changeworks status`: the items in flight, and what each waits on.

DESIGN §2.8 CLI. For every running execution of the state machine: its
name, the state it is in, how long it has been there, and the gate it
waits on (a person, repo CI or an Actions run). Read-only.

Rules decided here (the design is silent):

- **The state** is the last ``*StateEntered`` event of the execution's
  history (read newest first, a page of 25); "how long" is from that
  event's timestamp to now.
- **The gate** is the ``ITEM#`` ``TOKEN#<gate>`` row that names the
  execution and is not yet answered (``needs_info``, ``gate1``, ``ci``,
  ``gate2``); for an Actions run it is the state's name (``Implement``,
  ``Verify``, ...). The token itself is never read out or shown.
- The META status label (``triaged``, ``spec-ready``, ...) is shown
  when the table has it.
- No state machine is "nothing deployed"; no running execution is
  "nothing in flight".
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from changeworks.ops.deployed import MACHINE_NAME, NOTHING
from changeworks.ops.records import group

GATES = ("needs_info", "gate1", "ci", "gate2")
RUNS = {
    "Triage": "think run (triage)",
    "Draft": "think run (spec draft)",
    "Implement": "implement run",
    "Verify": "verify run",
}
WAITING_ON = {
    "needs_info": "the issue author's reply",
    "gate1": "Gate 1: spec approval",
    "ci": "repo CI on the draft PR",
    "gate2": "Gate 2: PR review",
}


@dataclass(frozen=True)
class InFlight:
    execution: str
    state: str
    since: datetime | None
    waiting_on: str
    status: str = ""


def current_state(sfn: Any, arn: str) -> tuple[str, datetime | None]:
    """The state an execution is in, and since when."""
    page = sfn.get_execution_history(
        executionArn=arn, reverseOrder=True, maxResults=25
    )
    for event in page.get("events", []):
        if str(event.get("type", "")).endswith("StateEntered"):
            details = event.get("stateEnteredEventDetails") or {}
            stamp = event.get("timestamp")
            return str(details.get("name") or "?"), (
                stamp if isinstance(stamp, datetime) else None
            )
    return "?", None


def waits(items: list[dict[str, Any]]) -> dict[str, tuple[str, str]]:
    """``execution -> (gate, META status)`` from the table's rows."""
    found: dict[str, tuple[str, str]] = {}
    for run in group(items):
        status = str(run.meta.get("status") or "")
        gate = ""
        for name in GATES:
            row = run.item.get(f"TOKEN#{name}")
            if row and row.get("token") and not row.get("answered"):
                gate = name
        found[run.execution] = (gate, status)
    return found


def in_flight(
    session: Any,
    table: Any,
    machine: str,
) -> list[InFlight] | None:
    """Running executions; None when there is no state machine."""
    sfn = session.client("stepfunctions")
    names: list[tuple[str, str]] = []
    try:
        pages = sfn.get_paginator("list_executions").paginate(
            stateMachineArn=machine, statusFilter="RUNNING"
        )
        for page in pages:
            names += [
                (e["name"], e["executionArn"]) for e in page["executions"]
            ]
    except sfn.exceptions.StateMachineDoesNotExist:
        return None
    rows = waits(table.scan()) if table is not None else {}
    out = []
    for name, arn in sorted(names):
        state, since = current_state(sfn, arn)
        gate, status = rows.get(name, ("", ""))
        waiting = WAITING_ON.get(gate) or RUNS.get(state) or ""
        out.append(InFlight(name, state, since, waiting, status))
    return out


def ago(seconds: float) -> str:
    seconds = max(0, int(seconds))
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    minutes = rest // 60
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"


def render(
    found: list[InFlight] | None,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> str:
    if found is None:
        return f"status: {NOTHING} (no {MACHINE_NAME} state machine)"
    if not found:
        return "status: nothing in flight"
    lines = [f"status: {len(found)} in flight"]
    for row in found:
        there = ago((now() - row.since).total_seconds()) if row.since else "?"
        parts = [f"  {row.execution:<18} {row.state:<16} {there:>7}"]
        if row.waiting_on:
            parts.append(f"waiting on {row.waiting_on}")
        if row.status:
            parts.append(f"[{row.status}]")
        lines.append("  ".join(parts))
    return "\n".join(lines)
