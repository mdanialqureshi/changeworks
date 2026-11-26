"""Record: settle the ledger, write the run's record, mirror labels.

DESIGN §2.2 step 11, §2.5 "Results labelling", §2.7, §3 "Labels".
Every path through the state machine ends here with a ``stop``, so this
stage must be safe to retry (Step Functions retries it five times).

Rules decided here (the design is silent):

- **What settles.** The ``RUN#<execution>`` ``RESERVATION`` (written
  by the ledger Lambda) is settled once, against the implement attempts
  (``ATTEMPT#1``, ``ATTEMPT#2``, ... until the first gap): on ``api``
  the sum of their ``paid_usd``; on ``plan`` the number of attempts
  (each is one run; throttled reruns count). Triage, spec and review
  usage is labelled in their own records but not settled: the
  reservation covers implement runs. No reservation (the item stopped
  before ``Reserve``) settles nothing. :func:`ledger.settle` is
  idempotent per reservation id, so a retried record refunds once.
- **Stop to status.** ``merged`` is ``done``. ``rejected`` is
  ``rejected`` with the refusal intake stored; a stop that is itself a
  refusal code (``R-AMBIGUOUS``) is ``rejected`` with that code.
  ``refused_at_gate1``, ``refused_at_gate2``, ``approval_timeout`` and
  ``paused`` are ``closed`` (``paused`` also sets the
  ``factory:paused`` flag). Every other stop (``needs_human``,
  ``ci_rounds``, ``budget_exceeded``, ``monthly_budget``, ``failed``,
  ...) is ``failed``. A ``rejected`` stop with no stored refusal is
  ``failed``: a rejection always carries its reason.
- **Labels mirror the table** (``labels.labels_for`` then
  ``labels.diff_labels``): the status, ``type:``/``risk:`` when known,
  ``reason:`` only with ``rejected``, the repo's ``autonomy:`` and the
  flags. Labels the factory does not own are never removed. Label
  writes are idempotent, so a retry repeats them harmlessly.
- **The RUN# record** sums ``paid_usd`` and ``list_usd`` over the
  attempts (Decimal) and lists the engines, models and billing modes
  seen, so every result names its route (§2.5). ``would_merge`` is true
  when a bench-mode run recorded the decision instead of merging.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any

from pydantic import ValidationError

from changeworks.contract import Refusal
from changeworks.labels import Status, diff_labels, labels_for
from changeworks.stages import (
    AUTONOMY,
    MAX_ATTEMPTS_SCANNED,
    MERGE,
    META,
    PR,
    RECORD,
    RESERVATION,
    GitHub,
    ItemRef,
    attempt_sk,
    get_fields,
    iso,
    meta_for,
    outcome,
    replace,
    repo_pk,
    update,
    utc_now,
)
from changeworks.state.autonomy import DOCS, RepoAutonomy
from changeworks.state.ledger import Reservation, Route, settle
from changeworks.state.table import TableLike, to_decimal

CLOSED_STOPS = frozenset(
    {"refused_at_gate1", "refused_at_gate2", "approval_timeout", "paused"}
)


def final_status(stop: str, meta: dict[str, Any]) -> tuple[Status, str | None]:
    """The status a stop leaves the item in, and its refusal if any."""
    if stop == "merged":
        return Status.DONE, None
    if stop in {r.value for r in Refusal}:
        return Status.REJECTED, stop
    if stop == "rejected":
        refusal = meta.get("refusal")
        if refusal in {r.value for r in Refusal}:
            return Status.REJECTED, str(refusal)
        return Status.FAILED, None
    if stop in CLOSED_STOPS:
        return Status.CLOSED, None
    return Status.FAILED, None


def auto_merge_for(table: TableLike, repo_id: int) -> list[str]:
    """The repo's earned ``auto_merge`` from ``REPO#``; [] if unknown.

    A missing or unreadable record is supervised (fail closed).
    """
    fields = get_fields(table, repo_pk(repo_id), AUTONOMY)
    if not fields:
        return []
    try:
        return list(RepoAutonomy.model_validate(fields).auto_merge)
    except ValidationError:
        return []


def autonomy_label(table: TableLike, repo_id: int) -> str:
    return DOCS if DOCS in auto_merge_for(table, repo_id) else "supervised"


def mirror_labels(
    table: TableLike, gh: GitHub, ref: ItemRef
) -> tuple[set[str], set[str]]:
    """Make the issue's factory labels match ``META``; (added, removed)."""
    meta = meta_for(table, ref)
    status = meta.get("status")
    if not status:
        return set(), set()
    status = Status(status)
    wanted = labels_for(
        status,
        task_class=meta.get("class"),
        risk=meta.get("risk"),
        reason=meta.get("refusal") if status is Status.REJECTED else None,
        autonomy=autonomy_label(table, ref.repo_id),
        paused=bool(meta.get("paused")),
        throttled=bool(meta.get("throttled")),
    )
    issue = gh.get_issue(ref.issue)
    add, remove = diff_labels(set(issue.labels), wanted)
    gh.add_labels(ref.issue, add)
    for label in sorted(remove):
        gh.remove_label(ref.issue, label)
    return add, remove


def attempts(table: TableLike, ref: ItemRef) -> list[dict[str, Any]]:
    """The implement attempts' records, from 1 to the first gap."""
    found = []
    for n in range(1, MAX_ATTEMPTS_SCANNED + 1):
        fields = get_fields(table, ref.run, attempt_sk(n))
        if not fields:
            break
        found.append(fields)
    return found


def record(
    item: dict[str, Any],
    stop: str,
    table: TableLike,
    gh: GitHub,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Settle, write ``RUN#<execution>``/``RECORD``, mirror labels."""
    ref = ItemRef.from_event(item)
    when = now or utc_now()
    meta = meta_for(table, ref)
    runs = attempts(table, ref)
    paid = sum((_money(a.get("paid_usd")) for a in runs), Decimal(0))
    listed = sum((_money(a.get("list_usd")) for a in runs), Decimal(0))

    settled: dict[str, Any] | None = None
    held = get_fields(table, ref.run, RESERVATION)
    if held:
        reservation = Reservation.model_validate(held)
        actual = paid if reservation.route is Route.API else len(runs)
        result = settle(table, reservation, actual)
        settled = {
            "actual": to_decimal(actual),
            "refunded": result.refunded,
            "overage": result.overage,
            "duplicate": result.duplicate,
        }

    status, refusal = final_status(stop, meta)
    fields: dict[str, Any] = {
        "status": status.value,
        "stopped": stop,
        "paused": stop == "paused" or bool(meta.get("paused")),
        "throttled": False,
    }
    if refusal is not None:
        fields["refusal"] = refusal
    if meta:
        update(table, ref.pk, META, **fields)
    else:  # stopped before intake wrote META for this execution
        replace(table, ref.pk, META, execution=ref.execution, **fields)

    pr = get_fields(table, ref.pk, PR)
    merged = get_fields(table, ref.pk, MERGE)
    replace(
        table,
        ref.run,
        RECORD,
        execution=ref.execution,
        repo_id=ref.repo_id,
        issue=ref.issue,
        stop=stop,
        status=status.value,
        refusal=refusal,
        task_class=meta.get("class"),
        risk=meta.get("risk"),
        attempts=len(runs),
        paid_usd=paid,
        list_usd=listed,
        engines=sorted({str(a["engine"]) for a in runs if a.get("engine")}),
        models=sorted({str(a["model"]) for a in runs if a.get("model")}),
        billing_modes=sorted(
            {str(a["billing_mode"]) for a in runs if a.get("billing_mode")}
        ),
        pr=pr.get("number") if pr.get("execution") == ref.execution else None,
        merge_sha=(
            merged.get("sha")
            if merged.get("execution") == ref.execution
            else None
        ),
        would_merge=bool(
            merged.get("execution") == ref.execution
            and merged.get("would_merge")
        ),
        settled=settled,
        recorded_at=iso(when),
    )
    mirror_labels(table, gh, ref)
    return outcome("recorded", status=status.value)


def _money(value: Any) -> Decimal:
    return Decimal(0) if value is None else to_decimal(value)
