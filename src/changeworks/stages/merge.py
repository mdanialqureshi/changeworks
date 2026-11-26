"""Route and merge: the verified head, and only it (DESIGN §2.2 10-11).

Two entry points, both deterministic, no model:

- :func:`route` (state ``AutoOrGate``, after repo CI is green): ``auto``
  for a ``docs`` item in a repo that has earned ``docs`` auto-merge and
  whose every changed path is a docs path; otherwise ``gate2`` (Gate 2:
  a review is requested). ``base_moved`` and ``needs_human`` are
  returned as such.
- :func:`merge` (state ``Merge``): ``merged``, ``base_moved`` (the
  state machine verifies again, as a round) or ``needs_human``.

Both re-read class, risk, ``auto_merge``, the verified SHAs and the
Gate 2 approval **from the table**, never from the event (§2.3); the
event's ``item`` contributes its keys only. Both use
:func:`gates.merge_decision` on facts read fresh from GitHub: the PR's
head now, the base branch's head now and the head commit's tree now.

Rules decided here (the design is silent):

- **Merge SHA** is the verified head recorded by publish
  (``ITEM#``/``PR`` ``head_sha``), passed as ``sha`` so GitHub refuses
  (409) if the head moved in between; a 409 is ``needs_human``
  (``head_moved``), never a retry.
- **Base moved never merges.** A base head that differs from verify's
  ``base_sha`` is ``base_moved`` before any merge call; GitHub's own
  "base branch was modified" / "not up to date" refusal (405/422) is
  ``base_moved`` too. Any other 405/422 is ``needs_human``
  (``merge_blocked``).
- **Gate 2 is re-validated at merge time**: the ``APPROVAL#gate2`` item
  (written by the gate Lambda) must name an allowlisted login whose
  permission, read now, is write or above; GitHub's review list must
  show that login's latest decisive review (approved, changes requested
  or dismissed) as ``APPROVED`` on the same ``commit_id``; and that
  commit must be the evidence head and the PR head now
  (:func:`gates.check_change_approval`). Anything less at merge time is
  ``needs_human`` (``no_valid_approval``): the state machine has no way
  back to Gate 2 from ``Merge``.
- **Auto-merge** needs all of: class ``docs`` in the table, ``"docs"`` in
  the repo's ``REPO#``/``AUTONOMY`` ``auto_merge`` (a missing or
  unreadable record is supervised), and every changed path recorded by
  publish passing :func:`contract.auto_merge_eligible`.
- **High risk never merges**, whatever else holds (defence in depth;
  intake refuses it first).
- **Drafts.** The PR is marked ready for review (GraphQL; REST cannot)
  when routed, and again before merging if it is still a draft.
- **Reviewers.** :func:`route` requests review from the ``reviewers``
  it is given (the approver allowlist, from SSM); the gate Lambda then
  only stores its task token.
- **A merge writes** ``ITEM#``/``MERGE`` and the autonomy evidence
  ``REPO#<repoId>``/``MERGE#<pr>`` (class, approver, ``human_edited``
  false: the merged head is the factory's verified commit).
- **Bench mode** (DESIGN §5: "records the would-merge decision instead
  of merging, so each task starts from its base"; the repo is in
  ``models.bench_repos``): :func:`route` makes every check it makes
  normally, then writes ``ITEM#``/``MERGE`` with ``would_merge`` true,
  ``sha`` none and the route it would have taken (``auto`` or
  ``gate2``), touches nothing on GitHub, and answers ``auto``;
  :func:`merge` then answers ``merged`` (``would_merge``) without a
  merge call and writes no autonomy evidence. Gate 2 is not asked: the
  bench measures the factory's decision, and the hidden scorer, not a
  reviewer, judges it.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from changeworks.contract import Risk, TaskClass, auto_merge_eligible
from changeworks.gates import (
    GateResult,
    MergeDecision,
    Reason,
    Review,
    check_change_approval,
    merge_decision,
)
from changeworks.github.client import (
    HeadMoved,
    MergeBlocked,
    PullRequest,
    PullReview,
)
from changeworks.labels import Status
from changeworks.stages import (
    MERGE,
    META,
    PR,
    GitHub,
    ItemRef,
    approval_sk,
    get_fields,
    iso,
    merge_history_sk,
    meta_for,
    outcome,
    replace,
    repo_pk,
    update,
    utc_now,
)
from changeworks.stages.record import auto_merge_for
from changeworks.state.table import TableLike

DECISIVE = frozenset({"APPROVED", "CHANGES_REQUESTED", "DISMISSED"})


@dataclass(frozen=True)
class Facts:
    """Everything a merge decision needs, from the table and GitHub."""

    task_class: TaskClass
    risk: Risk
    record: dict[str, Any]
    pr: PullRequest
    base_sha_now: str
    tree_now: str
    auto_merge: list[str]
    eligible: bool


def _facts(
    table: TableLike, gh: GitHub, ref: ItemRef
) -> Facts | dict[str, Any]:
    """The facts, or a ``needs_human`` result saying what is missing."""
    meta = meta_for(table, ref)
    record = get_fields(table, ref.pk, PR)
    if not meta.get("class") or not meta.get("risk"):
        return outcome("needs_human", reason="no_triage")
    if record.get("execution") != ref.execution or not record.get("number"):
        return outcome("needs_human", reason="no_pr")
    risk = Risk(meta["risk"])
    if risk is Risk.HIGH:
        return outcome("needs_human", reason="high_risk")
    pr = gh.get_pull(int(record["number"]))
    if pr.state != "open" or pr.merged:
        return outcome("needs_human", reason="pr_not_open")
    task_class = TaskClass(meta["class"])
    paths = [str(p) for p in record.get("changed_paths") or []]
    return Facts(
        task_class=task_class,
        risk=risk,
        record=record,
        pr=pr,
        base_sha_now=gh.branch_sha(str(record["base_ref"])),
        tree_now=gh.commit_tree(pr.head_sha),
        auto_merge=auto_merge_for(table, ref.repo_id),
        eligible=auto_merge_eligible(task_class, paths),
    )


def _decide(facts: Facts, approval: GateResult | None) -> MergeDecision:
    return merge_decision(
        verified_tree=str(facts.record["verified_tree"]),
        pushed_tree=facts.tree_now,
        verified_base_sha=str(facts.record["verified_base_sha"]),
        base_sha_now=facts.base_sha_now,
        verified_head_sha=str(facts.record["head_sha"]),
        pr_head_sha=facts.pr.head_sha,
        item_class=facts.task_class.value,
        auto_merge=facts.auto_merge,
        auto_merge_eligible=facts.eligible,
        change_approval=approval,
    )


_REFUSALS = {
    MergeDecision.NEEDS_HUMAN: "tree_mismatch",
    MergeDecision.REFUSE_HEAD_MOVED: "head_moved",
}


def route(
    item: dict[str, Any],
    table: TableLike,
    gh: GitHub,
    *,
    reviewers: Collection[str] = (),
    now: datetime | None = None,
    bench: bool = False,
) -> dict[str, Any]:
    """``auto`` (earned docs) or ``gate2``; see the module docstring."""
    ref = ItemRef.from_event(item)
    when = now or utc_now()
    facts = _facts(table, gh, ref)
    if isinstance(facts, dict):
        return facts
    decision = _decide(facts, None)
    if decision in _REFUSALS:
        return outcome("needs_human", reason=_REFUSALS[decision])
    if decision is MergeDecision.REVERIFY:
        return outcome("base_moved")
    if bench:
        would = "auto" if decision is MergeDecision.MERGE else "gate2"
        replace(
            table,
            ref.pk,
            MERGE,
            execution=ref.execution,
            sha=None,
            pr=facts.pr.number,
            head_sha=str(facts.record["head_sha"]),
            base_sha=facts.base_sha_now,
            tree=facts.tree_now,
            would_merge=True,
            would_route=would,
            auto=would == "auto",
            approved_by=None,
            merged_at=None,
            decided_at=iso(when),
        )
        update(table, ref.pk, PR, routed="bench", routed_at=iso(when))
        return outcome("auto", would_merge=True, would_route=would)
    if facts.pr.draft:
        gh.mark_ready_for_review(facts.pr.node_id)
    if decision is MergeDecision.MERGE:
        update(table, ref.pk, PR, routed="auto", routed_at=iso(when))
        return outcome("auto")
    if reviewers:
        gh.request_review(facts.pr.number, reviewers)
    update(table, ref.pk, PR, routed="gate2", routed_at=iso(when))
    return outcome("gate2")


def merge(
    item: dict[str, Any],
    table: TableLike,
    gh: GitHub,
    *,
    allowlist: Collection[str],
    now: datetime | None = None,
    bench: bool = False,
) -> dict[str, Any]:
    """Merge the verified head, or say why not."""
    ref = ItemRef.from_event(item)
    when = now or utc_now()
    if bench:
        return _would_merge(table, ref)
    facts = _facts(table, gh, ref)
    if isinstance(facts, dict):
        return facts
    approval_fields = get_fields(table, ref.pk, approval_sk("gate2"))
    approval = _gate2(gh, facts, approval_fields, allowlist)
    decision = _decide(facts, approval)
    if decision in _REFUSALS:
        return outcome("needs_human", reason=_REFUSALS[decision])
    if decision is MergeDecision.REVERIFY:
        return outcome("base_moved")
    if decision is MergeDecision.WAIT_GATE2:
        return outcome("needs_human", reason="no_valid_approval")

    auto = approval is None or not approval.ok
    if facts.pr.draft:
        gh.mark_ready_for_review(facts.pr.node_id)
    head = str(facts.record["head_sha"])
    try:
        sha = gh.merge_pull(facts.pr.number, head)
    except HeadMoved:
        return outcome("needs_human", reason="head_moved")
    except MergeBlocked as exc:
        if exc.base_moved:
            return outcome("base_moved")
        return outcome("needs_human", reason="merge_blocked")

    approved_by = None if auto else str(approval_fields.get("login"))
    replace(
        table,
        ref.pk,
        MERGE,
        execution=ref.execution,
        sha=sha,
        pr=facts.pr.number,
        head_sha=head,
        auto=auto,
        approved_by=approved_by,
        merged_at=iso(when),
    )
    replace(
        table,
        repo_pk(ref.repo_id),
        merge_history_sk(facts.pr.number),
        repo=str(ref.repo_id),
        **{"class": facts.task_class.value},
        approved_by=approved_by,
        human_edited=False,
        merged_at=iso(when),
        escape=False,
        execution=ref.execution,
    )
    update(table, ref.pk, META, status=Status.DONE.value)
    return outcome("merged", pr=facts.pr.number)


def _would_merge(table: TableLike, ref: ItemRef) -> dict[str, Any]:
    """Bench mode: the decision route recorded; no GitHub call."""
    held = get_fields(table, ref.pk, MERGE)
    if held.get("execution") != ref.execution or not held.get("would_merge"):
        return outcome("needs_human", reason="no_would_merge")
    update(table, ref.pk, META, status=Status.DONE.value)
    return outcome("merged", pr=held.get("pr"), would_merge=True)


def _gate2(
    gh: GitHub,
    facts: Facts,
    fields: dict[str, Any],
    allowlist: Collection[str],
) -> GateResult | None:
    """Gate 2's result now, or None if no approval was recorded."""
    login = fields.get("login")
    if not login:
        return None
    latest = _latest_decisive(gh.list_reviews(facts.pr.number), str(login))
    if (
        latest is None
        or latest.state.upper() != "APPROVED"
        or latest.commit_id != fields.get("commit_id")
    ):
        return GateResult.failed(Reason.NOT_APPROVED)
    return check_change_approval(
        Review(str(login), latest.state, latest.commit_id),
        allowlist=allowlist,
        permission=gh.collaborator_permission(str(login)),
        evidence_head_sha=str(facts.record["head_sha"]),
        pr_head_sha=facts.pr.head_sha,
    )


def _latest_decisive(
    reviews: list[PullReview], login: str
) -> PullReview | None:
    mine = [
        r
        for r in reviews
        if r.login.casefold() == login.casefold()
        and r.state.upper() in DECISIVE
    ]
    return mine[-1] if mine else None
