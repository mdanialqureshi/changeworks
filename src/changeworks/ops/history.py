"""`changeworks history --remote`: the ledger as Day 22 JSONL.

DESIGN §2.7: "``history --remote`` exports Day 22 JSONL for
``metrics.py`` and ``scorer.py``". Each line is a
:class:`changeworks.core.factory.history.Event`, so the core factory's
``read``, ``runs``, metrics and scorer take the file unchanged.

Rules decided here (the design is silent):

- **One run per execution**: every event carries ``run`` = the
  execution name and ``item`` = ``W-<repoId>-<issue>``.
- **Steps**, in order: ``intake`` (the run started), one ``triage`` per
  model triage (its decision), ``spec`` (drafted, with the spec hash),
  ``approve`` (Gate 1, by the approver), one ``implement`` per attempt
  (``implemented`` or its stop, with the round and the tokens), one
  ``verify`` and one ``review`` per verify run, ``release`` (Gate 2, by
  the reviewer), ``ship`` (the stop: ``merged``, ``would-merge`` in
  bench mode, or why it stopped) and ``regret`` (an escape the monitor
  marked).
- ``route`` is ``script`` when any model step of the run (an
  ``ATTEMPT#``, ``TRIAGE#``, ``DRAFT#`` or ``REVIEW#`` row) has
  ``engine`` ``scripted``, else ``live``. The engine is the one the
  workflow's ``report`` job says ran (``jobs.report``), stored as it
  came; a row without one (written before engines were reported) counts
  as live.
- **§2.5's labels** cannot go into a Day 22 line (its fields are an
  allowlist), so they go beside it: ``<name>.labels.jsonl``, one object
  per run (engine, model, billing mode, ``paid_usd``, ``list_usd`` as
  strings, attempts, throttles, job minutes, class, refusal, stop,
  ``would_merge``). ``engines`` lists every model step's engine.
  ``metrics --from`` reads both.
- **No text leaves the table**: no issue, spec, patch, prompt or model
  output has a field to go into; words are cut to Day 22's 40
  characters.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path
from typing import Any

from changeworks.core.factory.history import Event
from changeworks.ops.records import (
    RunRows,
    group,
    job_minutes,
    money,
    throttles,
    when,
)

_BAD = re.compile(r"[^\w .,'#:/+-]")
_SHA256 = re.compile(r"[0-9a-f]{64}")


def word(value: Any) -> str:
    return _BAD.sub("-", str(value or ""))[:40]


def _at(moment: datetime | None, fallback: float) -> float:
    return moment.timestamp() if moment else fallback


MODEL_ROWS = ("ATTEMPT", "TRIAGE", "DRAFT", "REVIEW")


def engines(run: RunRows) -> set[str]:
    """Every engine a model step of the run reported."""
    return {
        str(row["engine"])
        for kind in MODEL_ROWS
        for row in run.rows(kind)
        if row.get("engine")
    }


def route_label(run: RunRows) -> str:
    """``script`` if any model step ran the scripted engine, else live."""
    return "script" if "scripted" in engines(run) else "live"


def events(run: RunRows) -> list[Event]:
    """The run's Day 22 events, oldest first."""
    start = run.started()
    t0 = start.timestamp() if start else 0.0
    base = {
        "item": f"W-{run.repo_id}-{run.issue}",
        "request": f"#{run.issue}",
        "run": run.execution,
    }
    risk = run.meta.get("risk") or run.record.get("risk") or ""
    route = route_label(run)
    out: list[Event] = []

    def add(stage: str, outcome: str, at: float, **extra: Any) -> None:
        out.append(
            Event(
                at=at,
                stage=stage,  # type: ignore[arg-type]
                outcome=word(outcome),
                route=route,
                **base,
                **extra,
            )
        )

    add("intake", "started", t0)
    for row in run.rows("TRIAGE"):
        decided = row.get("decided") or {}
        said = decided.get("outcome") if isinstance(decided, dict) else None
        if said:
            add("triage", said, _at(when(row), t0))
    spec = run.item.get("SPEC", {})
    digest = str(spec.get("spec_hash") or "")
    digest = digest if _SHA256.fullmatch(digest) else ""
    if spec:
        add(
            "spec", "drafted", _at(when(spec, "drafted_at"), t0), sha256=digest
        )
    gate1 = run.item.get("APPROVAL#gate1", {})
    if gate1:
        add(
            "approve",
            "approved",
            _at(when(gate1, "at"), t0),
            by=word(gate1.get("login")),
            sha256=digest,
        )
    for row in run.rows("ATTEMPT"):
        said = row.get("outcome") or "unknown"
        usage = row.get("usage") or {}
        tokens = sum(
            int(usage.get(k) or 0) for k in ("input_tokens", "output_tokens")
        )
        add(
            "implement",
            "implemented" if said == "ok" else said,
            _at(when(row, "stored_at"), t0),
            rounds=int(row.get("round") or 0),
            tokens=tokens,
            risk=risk if risk in ("low", "medium", "high") else "",
        )
    for (attempt, round_), row in _pairs(run, "VERIFY"):
        add(
            "verify",
            row.get("outcome") or "unknown",
            _at(when(row, "stored_at"), t0),
            rounds=round_,
        )
        review = run.run.get(f"REVIEW#{attempt}#{round_}")
        if review and review.get("outcome"):
            add(
                "review",
                review["outcome"],
                _at(when(review, "reviewed_at", "stored_at"), t0),
                rounds=round_,
            )
    gate2 = run.item.get("APPROVAL#gate2", {})
    if gate2:
        add(
            "release",
            "approved",
            _at(when(gate2, "at"), t0),
            by=word(gate2.get("login")),
        )
    record = run.record
    if record:
        stop = str(record.get("stop") or "unknown")
        if record.get("would_merge"):
            stop = "would-merge"
        merged = run.item.get("MERGE", {})
        add(
            "ship",
            stop,
            _at(when(record, "recorded_at"), t0),
            by=word(merged.get("approved_by")),
        )
    for row in run.merges:
        if row.get("escape"):
            add("regret", "escape", _at(when(row, "escape_at"), t0))
    return out


def _pairs(run: RunRows, kind: str) -> list[tuple[tuple[int, int], dict]]:
    return [(k, row) for k, row in run.numbered(kind) if len(k) == 2]  # type: ignore[misc]


def labels(run: RunRows) -> dict[str, Any]:
    """§2.5's labels for one run (beside the Day 22 lines)."""
    attempts = run.rows("ATTEMPT")
    record = run.record
    paid = sum((money(a.get("paid_usd")) for a in attempts), money(0))
    listed = sum((money(a.get("list_usd")) for a in attempts), money(0))
    return {
        "run": run.execution,
        "repo_id": run.repo_id,
        "issue": run.issue,
        "task_class": run.meta.get("class") or record.get("task_class"),
        "risk": run.meta.get("risk") or record.get("risk"),
        "stop": record.get("stop"),
        "status": record.get("status") or run.meta.get("status"),
        "refusal": record.get("refusal") or run.meta.get("refusal"),
        "route": run.route(),
        "engines": sorted(engines(run)),
        "models": sorted(
            {str(a["model"]) for a in attempts if a.get("model")}
        ),
        "billing_modes": sorted(
            {str(a["billing_mode"]) for a in attempts if a.get("billing_mode")}
        ),
        "attempts": len(attempts),
        "throttles": throttles(run),
        "paid_usd": str(paid),
        "list_usd": str(listed),
        "job_minutes": job_minutes(run),
        "would_merge": bool(record.get("would_merge")),
        "pr": record.get("pr"),
    }


def export(items: Iterable[dict[str, Any]]) -> tuple[list[Event], list[dict]]:
    """Every run's events (by run, oldest first) and its labels."""
    runs = group(items)
    found: list[Event] = []
    for run in runs:
        found += events(run)
    return found, [labels(run) for run in runs]


def labels_path(path: Path) -> Path:
    return path.with_name(path.stem + ".labels.jsonl")


def write(path: Path, found: list[Event], tags: list[dict[str, Any]]) -> None:
    """Write the JSONL and its labels file (both replaced)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps(e.model_dump(exclude_defaults=True)) for e in found]
    path.write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")
    labels_path(path).write_text(
        "".join(json.dumps(t, sort_keys=True) + "\n" for t in tags),
        encoding="utf-8",
    )


def read_labels(path: Path) -> dict[str, dict[str, Any]]:
    """The labels file beside ``path``, by run ({} if there is none)."""
    beside = labels_path(path)
    if not beside.is_file():
        return {}
    found = {}
    for number, line in enumerate(beside.read_text().splitlines(), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{beside}:{number} is not JSON") from exc
        if not isinstance(row, dict) or not isinstance(row.get("run"), str):
            raise ValueError(f"{beside}:{number} names no run")  # noqa: TRY004
        found[row["run"]] = row
    return found
