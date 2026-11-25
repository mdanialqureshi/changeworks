"""Publish: push the verified patch, check the tree, open the draft PR.

DESIGN §2.2 steps 9-10 [BL-4]. No model runs here. In order:

1. Read what was verified from the table: the approved spec, the
   implement attempt's patch, and verify's ``tree`` and ``base_sha``.
2. Push the stored patch onto ``base_sha`` with the ``publish``-scoped
   token (Git Data API), re-reading the pushed commit's tree.
3. ``gates.tree_check(verified, pushed)``: any mismatch is
   ``needs_human``, with no PR and no check run.
4. Open the draft PR (or reuse this execution's open PR) with the
   evidence packet as its body.
5. Only then post the ``changeworks/verify`` check run (success) on the
   pushed head SHA, with the ``checks``-scoped token.

Outcomes, as ``pipeline/asl.py``'s ``Published`` choice expects: ``ok``
(with ``pr``) or ``needs_human`` (with ``reason``).

Rules decided here (the design is silent):

- **Every input must agree** or the item goes to a person
  (``needs_human``): verify's outcome is ``pass``; the attempt's
  ``spec_hash``, the stored spec's and Gate 1's approved hash are one
  hash; the risk is not high; and no path the patch touches is
  protected (verify refuses these first; this is defence in depth).
- **A patch that cannot be pushed exactly** (:class:`PatchError`) is
  ``needs_human``; GitHub errors propagate, so Step Functions' retry
  and ``Catch`` handle outages.
- **On a tree mismatch the branch stays** for a person to inspect; it
  carries no PR and no check run, so nothing can merge it.
- **One PR per execution.** A re-publish (after a base moved and verify
  ran again) force-moves the execution's branch and updates the PR body;
  the new head needs a new Gate 2 approval and gets its own check run.
- **The evidence packet** is built from the table's structured fields
  only (verify's checks, holdouts and test counts, hashes, SHAs), each
  value neutralised, ``|`` escaped and ``@`` written ``&#64;``. It says
  ``Closes #<issue>`` so the merge closes the issue.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from changeworks.contract import Risk, TaskClass, risk_for
from changeworks.gates import tree_check
from changeworks.github.client import PatchError, changed_paths
from changeworks.labels import Status
from changeworks.stages import (
    CHECK_RUN_NAME,
    META,
    PR,
    SPEC,
    GitHub,
    ItemRef,
    approval_sk,
    attempt_sk,
    get_fields,
    iso,
    meta_for,
    outcome,
    publish_sk,
    replace,
    update,
    utc_now,
    verify_sk,
)
from changeworks.stages.record import mirror_labels
from changeworks.state.table import TableLike
from changeworks.untrusted import neutralise


def publish(
    item: dict[str, Any],
    round: int,
    attempt: int,
    table: TableLike,
    gh: GitHub,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Push, tree-check, open the PR, then post the check run."""
    ref = ItemRef.from_event(item)
    when = now or utc_now()
    sk = publish_sk(attempt, round)

    def refuse(reason: str, **facts: Any) -> dict[str, Any]:
        replace(
            table,
            ref.run,
            sk,
            outcome="needs_human",
            reason=reason,
            at=iso(when),
            **facts,
        )
        return outcome("needs_human", reason=reason)

    meta = meta_for(table, ref)
    spec = get_fields(table, ref.pk, SPEC)
    approval = get_fields(table, ref.pk, approval_sk("gate1"))
    run = get_fields(table, ref.run, attempt_sk(attempt))
    verify = get_fields(table, ref.run, verify_sk(attempt, round))

    if not meta.get("class") or not meta.get("risk"):
        return refuse("no_triage")
    if Risk(meta["risk"]) is Risk.HIGH:
        return refuse("high_risk")
    if spec.get("execution") != ref.execution or not spec.get("spec_hash"):
        return refuse("no_spec")
    hashes = {spec.get("spec_hash"), approval.get("spec_hash")}
    hashes.add(run.get("spec_hash"))
    if len(hashes) != 1:
        return refuse("spec_mismatch")
    if verify.get("outcome") != "pass":
        return refuse("not_verified")
    verified_tree, base_sha = verify.get("tree"), verify.get("base_sha")
    patch = run.get("patch")
    if not verified_tree or not base_sha or not isinstance(patch, str):
        return refuse("missing_evidence")

    task_class = TaskClass(meta["class"])
    try:
        paths = changed_paths(patch)
    except PatchError as exc:
        return refuse("patch", detail=str(exc))
    if risk_for(task_class, paths) is Risk.HIGH:
        return refuse("protected_path", paths=paths)

    message = (
        f"changeworks: {neutralise(spec.get('draft', {}).get('title', ''))}"
        f"\n\nItem {ref.execution}, attempt {attempt}, round {round}.\n"
        f"Spec {spec['spec8']}.\n"
    )
    try:
        pushed = gh.push_patch(str(base_sha), ref.branch, patch, message)
    except PatchError as exc:
        return refuse("patch", detail=str(exc))

    check = tree_check(str(verified_tree), pushed.tree_sha)
    if not check.ok:
        return refuse(
            "tree_mismatch",
            verified_tree=str(verified_tree),
            pushed_tree=pushed.tree_sha,
            commit_sha=pushed.commit_sha,
            branch=pushed.branch,
        )

    title = f"#{ref.issue}: {_cell(spec.get('draft', {}).get('title', ''))}"
    body = evidence_packet(
        ref,
        attempt=attempt,
        round_=round,
        meta=meta,
        spec=spec,
        approval=approval,
        verify=verify,
        head_sha=pushed.commit_sha,
        tree_sha=pushed.tree_sha,
        paths=paths,
    )
    previous = get_fields(table, ref.pk, PR)
    pr = None
    if previous.get("execution") == ref.execution and previous.get("number"):
        current = gh.get_pull(int(previous["number"]))
        if current.state == "open":
            pr = current
    if pr is None:
        pr = gh.open_pull_for(ref.branch)
    if pr is None:
        default = meta.get("default_branch") or gh.default_branch()
        pr = gh.create_draft_pr(ref.branch, str(default), title, body)
    else:
        gh.update_pr_body(pr.number, body)

    # Only after the tree check: the App vouches for this exact head.
    check_run = gh.create_check_run(
        pushed.commit_sha,
        CHECK_RUN_NAME,
        "success",
        f"Verified tree {pushed.tree_sha[:12]}",
        f"Verify passed on base `{base_sha}`; the pushed tree "
        f"`{pushed.tree_sha}` is the verified tree.",
        external_id=ref.execution,
    )
    replace(
        table,
        ref.pk,
        PR,
        execution=ref.execution,
        number=pr.number,
        node_id=pr.node_id,
        branch=ref.branch,
        base_ref=pr.base_ref,
        head_sha=pushed.commit_sha,
        verified_tree=str(verified_tree),
        verified_base_sha=str(base_sha),
        changed_paths=paths,
        attempt=attempt,
        round=round,
        check_run_id=check_run,
        published_at=iso(when),
    )
    replace(
        table,
        ref.run,
        sk,
        outcome="ok",
        pr=pr.number,
        commit_sha=pushed.commit_sha,
        tree_sha=pushed.tree_sha,
        verified_tree=str(verified_tree),
        check_run_id=check_run,
        at=iso(when),
    )
    update(table, ref.pk, META, status=Status.PR_OPEN.value)
    mirror_labels(table, gh, ref)
    return outcome("ok", pr=pr.number)


def evidence_packet(
    ref: ItemRef,
    *,
    attempt: int,
    round_: int,
    meta: dict[str, Any],
    spec: dict[str, Any],
    approval: dict[str, Any],
    verify: dict[str, Any],
    head_sha: str,
    tree_sha: str,
    paths: list[str],
) -> str:
    """The PR body: what was verified, from the table's fields only."""
    rows = [
        ("Item", f"`{ref.execution}` (attempt {attempt}, round {round_})"),
        ("Class / risk", f"`{meta.get('class')}` / `{meta.get('risk')}`"),
        (
            "Spec",
            (
                f"`{spec.get('spec8')}` v{spec.get('version')}, approved by "
                f"`{approval.get('login', '?')}`"
            ),
        ),
        ("Base", f"`{verify.get('base_sha')}`"),
        ("Head", f"`{head_sha}`"),
        ("Verified tree", f"`{tree_sha}` (pushed tree matches)"),
    ]
    checks = verify.get("checks") or []
    if isinstance(checks, list) and checks:
        rows.append(
            (
                "Checks",
                ", ".join(
                    f"{c.get('name')}: {'pass' if c.get('ok') else 'fail'}"
                    for c in checks
                    if isinstance(c, dict)
                ),
            )
        )
    holdouts = verify.get("holdouts")
    if isinstance(holdouts, dict):
        rows.append(
            (
                "Holdouts",
                f"{holdouts.get('passed')}/{holdouts.get('total')} passed",
            )
        )
    tests = verify.get("tests")
    if isinstance(tests, dict):
        rows.append(("Tests", f"{tests.get('before')} → {tests.get('after')}"))
    lines = [
        (
            "Changeworks evidence packet. Verified offline with holdout tests "
            "before this PR was opened."
        ),
        "",
        f"Closes #{ref.issue}",
        "",
        "| Evidence | Value |",
        "|---|---|",
    ]
    lines += [f"| {name} | {_cell(value)} |" for name, value in rows]
    lines += ["", "Changed files:", ""]
    lines += [f"- `{_cell(path)}`" for path in paths]
    lines += [
        "",
        (
            "The `changeworks/verify` check run is posted on the head only "
            "after the tree check. A new push invalidates approvals."
        ),
    ]
    return "\n".join(lines) + "\n"


def _cell(value: Any) -> str:
    text = " ".join(neutralise(str(value)).split())
    return text.replace("|", "\\|").replace("@", "&#64;")
