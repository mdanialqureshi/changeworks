"""The table's rows, grouped by execution (one work item's run).

``status``, ``cost``, ``metrics`` and ``history --remote`` all read the
same rows: everything under ``RUN#<execution>``, the ``ITEM#`` rows that
name that execution, and the repo's ``MERGE#`` evidence for it.

Rules decided here (the design is silent):

- **An execution** is any ``W-<repoId>-<issue>-<n>`` that owns a
  ``RUN#`` partition or is named by an ``ITEM#`` row. ``ITEM#`` rows
  are replaced on each new execution, so an older execution keeps only
  its ``RUN#`` rows.
- Runs are ordered by repo, issue and ``n``.
- Timestamps are the ISO strings the stages write; one that does not
  parse is ignored, never guessed.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any

EXECUTION_RE = re.compile(r"W-([0-9]+)-([0-9]+)-([0-9]+)")
_NUMBERED = re.compile(r"^(?P<kind>[A-Z]+)#(?P<a>[0-9]+)(?:#(?P<b>[0-9]+))?$")


@dataclass
class RunRows:
    """One execution's rows."""

    execution: str
    repo_id: int
    issue: int
    n: int
    run: dict[str, dict[str, Any]] = field(default_factory=dict)
    item: dict[str, dict[str, Any]] = field(default_factory=dict)
    merges: list[dict[str, Any]] = field(default_factory=list)

    def numbered(self, kind: str) -> list[tuple[tuple[int, ...], dict]]:
        """``RUN#`` rows ``KIND#a`` or ``KIND#a#b``, in number order."""
        found = []
        for sk, row in self.run.items():
            match = _NUMBERED.match(sk)
            if match and match["kind"] == kind:
                key = tuple(int(x) for x in (match["a"], match["b"]) if x)
                found.append((key, row))
        return sorted(found, key=lambda pair: pair[0])

    def rows(self, kind: str) -> list[dict[str, Any]]:
        return [row for _, row in self.numbered(kind)]

    @property
    def record(self) -> dict[str, Any]:
        return self.run.get("RECORD", {})

    @property
    def reservation(self) -> dict[str, Any]:
        return self.run.get("RESERVATION", {})

    @property
    def meta(self) -> dict[str, Any]:
        return self.item.get("META", {})

    def route(self) -> str:
        """``plan`` or ``api``: the reservation's, else an attempt's."""
        route = self.reservation.get("route")
        if route:
            return str(route)
        for attempt in self.rows("ATTEMPT"):
            mode = attempt.get("billing_mode")
            if mode:
                return "api" if mode == "api" else "plan"
        return "none"

    def started(self) -> datetime | None:
        times = [t for t in (when(r) for r in self.all_rows()) if t]
        return min(times) if times else None

    def all_rows(self) -> Iterable[dict[str, Any]]:
        yield from self.run.values()
        yield from self.item.values()


def group(items: Iterable[dict[str, Any]]) -> list[RunRows]:
    """Every execution's rows, from a whole-table scan."""
    runs: dict[str, RunRows] = {}

    def get(execution: str) -> RunRows | None:
        match = EXECUTION_RE.fullmatch(execution)
        if not match:
            return None
        if execution not in runs:
            repo, issue, n = (int(x) for x in match.groups())
            runs[execution] = RunRows(execution, repo, issue, n)
        return runs[execution]

    for row in items:
        pk, sk = str(row.get("pk", "")), str(row.get("sk", ""))
        if pk.startswith("RUN#"):
            found = get(pk[4:])
            if found is not None:
                found.run[sk] = row
        elif pk.startswith("ITEM#") and row.get("execution"):
            found = get(str(row["execution"]))
            if found is not None:
                found.item[sk] = row
        elif pk.startswith("REPO#") and sk.startswith("MERGE#"):
            execution = row.get("execution")
            found = get(str(execution)) if execution else None
            if found is not None:
                found.merges.append(row)
    return sorted(runs.values(), key=lambda r: (r.repo_id, r.issue, r.n))


TIME_FIELDS = (
    "recorded_at",
    "stored_at",
    "reviewed_at",
    "drafted_at",
    "triaged_at",
    "waiting_since",
    "merged_at",
    "decided_at",
    "created_at",
    "at",
)


def when(row: dict[str, Any], *names: str) -> datetime | None:
    """The first of ``names`` (or any time field) that parses."""
    for name in names or TIME_FIELDS:
        value = row.get(name)
        if isinstance(value, str):
            try:
                parsed = datetime.fromisoformat(value)
            except ValueError:
                continue
            if parsed.tzinfo is not None:
                return parsed
    return None


def money(value: Any) -> Decimal:
    """A stored amount as Decimal (absent or unreadable is 0)."""
    if value is None or isinstance(value, bool):
        return Decimal(0)
    try:
        return Decimal(str(value))
    except ArithmeticError, ValueError:
        return Decimal(0)


def job_minutes(run: RunRows) -> int:
    """Actions minutes the jobs reported (each job rounds up), est."""
    total = 0
    sources = [a.get("claude") for a in run.rows("ATTEMPT")]
    sources += [r.get("think") for r in run.rows("TRIAGE")]
    sources += [r.get("think") for r in run.rows("DRAFT")]
    sources += [r.get("review") for r in run.rows("REVIEW")]
    for meta in sources:
        if not isinstance(meta, dict):
            continue
        ms = meta.get("duration_ms")
        if isinstance(ms, (int, Decimal)) and not isinstance(ms, bool):
            total += max(1, -(-int(ms) // 60000))
    return total


def throttles(run: RunRows) -> int:
    return sum(a.get("outcome") == "throttled" for a in run.rows("ATTEMPT"))
