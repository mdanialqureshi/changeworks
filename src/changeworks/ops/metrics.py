"""`changeworks metrics`: what the ledger says, with honest intervals.

DESIGN §5 "Metrics" and §2.7. Reads an exported ledger
(``--from FILE``: Day 22 JSONL plus its ``.labels.jsonl``) or the
deployed table, and reports, each as ``k/n (95% CI lo–hi%)`` from
:func:`changeworks.core.stats.fmt_rate`:

- **resolved**: merged runs of all runs (live). On a bench, resolved is
  would-merge *and* the hidden scorer passes, which only ``changeworks
  bench`` knows; this command then shows would-merge and says so;
- **refusals** (runs refused with an ``R-`` code, by code), **needs-info**
  (runs whose triage asked), **escapes** (merged runs the monitor later
  marked), **throttles** and reruns;
- **cost per merged change**: all spend, failed runs included, divided
  by merged runs, as ``paid_usd`` and ``list_usd``;
- **pass^k**: tasks whose first k runs all resolved, of tasks with at
  least k runs (needs a ``task`` label per run, which a bench pass
  writes; otherwise "n/a");
- the core factory's output lines (implemented, merged, autonomy,
  rework, stops) from :func:`changeworks.core.factory.metrics.output`.

Rules decided here (the design is silent):

- A run with no ``ship`` event is still in flight and is left out of
  every rate (it has no outcome yet); the count of them is shown.
- Cost per merged change with no merge is "n/a", never a division by 0.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any

from changeworks.core.factory.history import Event, read, runs
from changeworks.core.factory.metrics import output, summarise
from changeworks.core.stats import fmt_rate
from changeworks.ops.history import read_labels
from changeworks.ops.records import money


@dataclass
class Metrics:
    runs: int
    in_flight: int
    resolved: str
    resolved_kind: str  # "merged" or "would-merge (scorer not run)"
    refusals: str
    refusal_codes: dict[str, int]
    needs_info: str
    escapes: str
    throttles: int
    reruns: int
    paid_usd: Decimal
    list_usd: Decimal
    per_merged_paid: str
    per_merged_list: str
    pass_k: str
    core: dict[str, str] = field(default_factory=dict)


def pass_k(results: Mapping[str, list[bool]], k: int) -> tuple[int, int]:
    """``(passed, tasks)``: first k runs all resolved, of tasks with ≥k."""
    eligible = {t: r[:k] for t, r in results.items() if len(r) >= k}
    return sum(all(r) for r in eligible.values()), len(eligible)


def compute(
    events: list[Event],
    labels: Mapping[str, Mapping[str, Any]] | None = None,
    k: int = 3,
) -> Metrics:
    """Metrics from Day 22 events and their labels (by run)."""
    labels = labels or {}
    grouped = runs(events)
    done = {
        name: evs
        for name, evs in grouped.items()
        if any(e.stage == "ship" for e in evs)
    }
    n = len(done)
    ship = {
        name: [e for e in evs if e.stage == "ship"][-1]
        for name, evs in done.items()
    }
    merged = [name for name, e in ship.items() if e.outcome == "merged"]
    would = [name for name, e in ship.items() if e.outcome == "would-merge"]
    bench = bool(would) and not merged
    resolved = would if bench else merged
    codes: Counter[str] = Counter()
    for name in done:
        tag = labels.get(name, {})
        code = tag.get("refusal") or ""
        if not code and ship[name].outcome.startswith("R-"):
            code = ship[name].outcome
        if str(code).startswith("R-"):
            codes[str(code)] += 1
    asked = [
        name
        for name, evs in done.items()
        if any(e.stage == "triage" and e.outcome == "needs_info" for e in evs)
    ]
    escaped = [
        name for name in merged if any(e.stage == "regret" for e in done[name])
    ]
    tags = [labels.get(name, {}) for name in done]
    throttled = sum(int(t.get("throttles") or 0) for t in tags)
    attempts = sum(int(t.get("attempts") or 0) for t in tags)
    implemented = sum(
        1 for name in done if any(e.stage == "implement" for e in done[name])
    )
    paid = sum((money(t.get("paid_usd")) for t in tags), Decimal(0))
    listed = sum((money(t.get("list_usd")) for t in tags), Decimal(0))
    per_paid = per_list = "n/a (nothing merged)"
    if resolved:
        per_paid = f"${paid / len(resolved):.4f}"
        per_list = f"${listed / len(resolved):.4f}"
    by_task: dict[str, list[bool]] = {}
    for name in done:
        task = labels.get(name, {}).get("task")
        if task:
            by_task.setdefault(str(task), []).append(
                bool(labels[name].get("resolved", name in resolved))
            )
    passed, tasks = pass_k(by_task, k)
    summaries = [summarise(name, evs) for name, evs in done.items()]
    return Metrics(
        runs=n,
        in_flight=len(grouped) - n,
        resolved=fmt_rate(len(resolved), n),
        resolved_kind="would-merge (scorer not run)" if bench else "merged",
        refusals=fmt_rate(sum(codes.values()), n),
        refusal_codes=dict(sorted(codes.items())),
        needs_info=fmt_rate(len(asked), n),
        escapes=fmt_rate(len(escaped), len(merged)),
        throttles=throttled,
        reruns=max(0, attempts - implemented),
        paid_usd=paid,
        list_usd=listed,
        per_merged_paid=per_paid,
        per_merged_list=per_list,
        pass_k=fmt_rate(passed, tasks)
        if tasks
        else "n/a (no task run k times)",
        core=output(summaries) if summaries else {},
    )


def from_file(path: Path, k: int = 3) -> Metrics:
    return compute(read(path), read_labels(path), k)


def render(m: Metrics, k: int = 3, source: str = "") -> str:
    lines = [f"metrics{f' ({source})' if source else ''}"]
    if m.runs == 0:
        lines.append("  no finished runs yet")
        if m.in_flight:
            lines.append(f"  in flight: {m.in_flight}")
        return "\n".join(lines)
    codes = ", ".join(f"{c} {n}" for c, n in m.refusal_codes.items())
    rows = [
        (f"resolved ({m.resolved_kind})", m.resolved),
        ("refusals", m.refusals + (f": {codes}" if codes else "")),
        ("needs-info", m.needs_info),
        ("escapes (of merged)", m.escapes),
        ("throttles", str(m.throttles)),
        ("reruns", str(m.reruns)),
        ("spend", f"paid ${m.paid_usd:.4f}, list ${m.list_usd:.4f}"),
        (
            "per merged change",
            f"paid {m.per_merged_paid}, list {m.per_merged_list}",
        ),
        (f"pass^{k}", m.pass_k),
    ]
    rows += [(f"core: {name}", value) for name, value in m.core.items()]
    width = max(len(name) for name, _ in rows)
    lines += [f"  {name:<{width}}  {value}" for name, value in rows]
    if m.in_flight:
        lines.append(f"  ({m.in_flight} run(s) still in flight, left out)")
    return "\n".join(lines)


def labels_by_run(tags: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    return {str(t["run"]): dict(t) for t in tags if t.get("run")}
