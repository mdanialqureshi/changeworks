"""The waits for people and repo CI: ``WaitInfo``, ``Gate1``, ``CiWait``,
``Gate2`` (DESIGN §2.2 steps 2, 4, 9-10; §2.3).

Each is a ``.waitForTaskToken`` task: this Lambda stores the token at
``ITEM#`` / ``TOKEN#<gate>``, posts what the gate needs posted, and
returns; ingress resumes the execution later (``SendTaskSuccess`` with
``{"outcome": ...}``) when the person or CI answers. Gate tokens never
leave DynamoDB (§2.1 "Invariant").

| stage        | posts                                     | outcomes ingress sends |
|--------------|-------------------------------------------|------------------------|
| ``needs_info``| the triage questions, once                | ``answered``           |
| ``gate1``    | nothing (the spec comment holds the ask)  | ``approved``, ``redraft``, ``refused`` |
| ``ci``       | nothing                                   | ``green``, ``red``     |
| ``gate2``    | nothing (route requested the review)      | ``approved``, ``new_push``, ``refused`` |

Rules decided here (the design is silent):

- **A signal that came first counts.** Ingress records a valid Gate 1
  approval (``APPROVAL#gate1``), a Gate 2 approval (``APPROVAL#gate2``)
  and a CI result (``CI#<head>``) even when nothing is waiting yet, so a
  fast person or a fast CI is not lost. On arrival the gate checks them
  against the current spec hash, issue digest and PR head, and resumes
  at once if one still holds.
- **Paused**: the gate answers ``paused`` at once (``SendTaskSuccess``),
  and the state machine stops the item on its next stage; no gate waits
  out a pause.
- **The ask is posted once** per (execution, ``asked``): a marker
  ``RUN#<execution>`` / ``ASKED#<asked>`` is written (if absent) before
  the comment, so a retry never posts twice.
- The stored token item carries the execution, the counters and, for
  ``ci`` and ``gate2``, the head SHA publish recorded, so ingress resumes
  only the wait it belongs to.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import datetime
from typing import Any

from changeworks.lambdas import common
from changeworks.stages import (
    PR,
    SPEC,
    TRIAGE,
    GitHub,
    ItemRef,
    StageError,
    approval_sk,
    get_fields,
    iso,
    replace,
    token_sk,
)
from changeworks.stages.intake import needs_info_comment
from changeworks.state.table import IF_ABSENT, ConditionFailed, TableLike

GATES = ("needs_info", "gate1", "ci", "gate2")


def ci_sk(head_sha: str) -> str:
    return f"CI#{head_sha}"


def run(
    event: dict[str, Any],
    *,
    table: TableLike,
    gh: Callable[[], GitHub],
    sfn: Any,
    params: Any,
    now: Callable[[], datetime] = common.utc_now,
) -> dict[str, Any]:
    gate = event["stage"]
    if gate not in GATES:
        raise ValueError(f"not a gate: {gate!r}")
    token = event["task_token"]
    if not isinstance(token, str) or not token:
        raise ValueError("no task token")
    ref = ItemRef.from_event(event["item"])
    when = now()
    if common.killswitch(params).is_paused():
        resume(sfn, token, "paused")
        return {"gate": gate, "resumed": "paused"}

    head = None
    if gate in ("ci", "gate2"):
        pr = get_fields(table, ref.pk, PR)
        if pr.get("execution") != ref.execution or not pr.get("head_sha"):
            raise StageError(f"{gate}: no PR recorded for this execution")
        head = str(pr["head_sha"])
    replace(
        table,
        ref.pk,
        token_sk(gate),
        execution=ref.execution,
        token=token,
        token_sha256=common.sha256(token),
        waiting_since=iso(when),
        head_sha=head,
        round=event.get("round"),
        attempt=event.get("attempt"),
        asked=event.get("asked"),
        drafts=event.get("drafts"),
    )

    if gate == "needs_info":
        _ask(table, gh, ref, event, when)
    early = _early_answer(table, gh, ref, gate, head)
    if early is not None:
        resume(sfn, token, early)
        mark_used(table, ref, gate, early, when)
        return {"gate": gate, "resumed": early}
    return {"gate": gate, "waiting": True}


def _ask(
    table: TableLike,
    gh: Callable[[], GitHub],
    ref: ItemRef,
    event: dict[str, Any],
    when: datetime,
) -> None:
    triage = get_fields(table, ref.pk, TRIAGE)
    if triage.get("execution") != ref.execution:
        raise StageError("needs_info: no triage for this execution")
    questions = [str(q) for q in triage.get("questions") or []]
    if not questions:
        raise StageError("needs_info: triage stored no questions")
    marker = f"ASKED#{event.get('asked')}"
    try:
        table.put(
            {"pk": ref.run, "sk": marker, "at": iso(when)}, condition=IF_ABSENT
        )
    except ConditionFailed:
        return  # asked already (a retried invocation)
    comment = gh().create_comment(ref.issue, needs_info_comment(questions))
    table.put(
        {"pk": ref.run, "sk": marker, "at": iso(when), "comment": comment}
    )


def _early_answer(
    table: TableLike,
    gh: Callable[[], GitHub],
    ref: ItemRef,
    gate: str,
    head: str | None,
) -> str | None:
    if gate == "gate1":
        approval = get_fields(table, ref.pk, approval_sk("gate1"))
        spec = get_fields(table, ref.pk, SPEC)
        if (
            approval.get("execution") == ref.execution
            and spec.get("execution") == ref.execution
            and approval.get("spec_hash")
            and approval.get("spec_hash") == spec.get("spec_hash")
            and gh().get_issue(ref.issue).digest == spec.get("issue_digest")
        ):
            return "approved"
    if gate == "gate2" and head is not None:
        approval = get_fields(table, ref.pk, approval_sk("gate2"))
        if (
            approval.get("execution") == ref.execution
            and approval.get("commit_id") == head
        ):
            return "approved"
    if gate == "ci" and head is not None:
        result = get_fields(table, ref.pk, ci_sk(head)).get("outcome")
        if result in ("green", "red"):
            return str(result)
    return None


def resume(sfn: Any, token: str, result: str) -> None:
    """``SendTaskSuccess`` with ``{"outcome": result}`` (keys only)."""
    sfn.send_task_success(
        taskToken=token, output=json.dumps({"outcome": result})
    )


def mark_used(
    table: TableLike, ref: ItemRef, gate: str, result: str, when: datetime
) -> None:
    """Drop the token from the table once it has been answered."""
    held = get_fields(table, ref.pk, token_sk(gate))
    held.pop("token", None)
    replace(
        table,
        ref.pk,
        token_sk(gate),
        **held,
        answered=result,
        answered_at=iso(when),
    )


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    secrets = common.secrets("gate")
    result = run(
        event,
        table=common.table(),
        gh=lambda: common.github(event["item"], secrets),
        sfn=common.client("stepfunctions"),
        params=common.params(),
    )
    common.log("gate", **common.stage_keys(event), result=result)
    return result
