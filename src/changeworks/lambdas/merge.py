"""``AutoOrGate`` and ``Merge``: route after green CI, then merge.

DESIGN §2.2 steps 10-11. Input: ``_keys("route")`` or ``_keys("merge")``.

- ``route`` runs :func:`changeworks.stages.merge.route` with the
  approver allowlist as reviewers: ``auto``, ``gate2``, ``base_moved``
  or ``needs_human``.
- ``merge`` runs :func:`changeworks.stages.merge.merge` with the same
  allowlist: ``merged``, ``base_moved`` or ``needs_human``.

``paused`` when the kill switch is on (neither ``Routed`` nor
``Merged`` has that branch: the item stops ``needs_human``).

Idempotent: a merge already recorded for this execution
(``ITEM#`` / ``MERGE``) answers ``merged`` without calling GitHub, so a
retried invocation never merges or records twice. ``route`` only marks
the PR ready and requests reviews, which GitHub treats as idempotent.

**Bench mode** is on for a repo whose ID is in ``models.bench_repos``
(a list of repo IDs in the ``models`` parameter, which every Lambda can
already read; ``changeworks bench`` sets it for a pass and clears it
after): route and merge record the would-merge decision instead of
merging (:mod:`changeworks.stages.merge`).
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Any

from changeworks.lambdas import common
from changeworks.stages import MERGE, GitHub, ItemRef, get_fields, outcome
from changeworks.stages import merge as stage
from changeworks.state.table import TableLike


def run(
    event: dict[str, Any],
    *,
    table: TableLike,
    gh: Callable[[], GitHub],
    params: Any,
    now: Callable[[], datetime] = common.utc_now,
) -> dict[str, Any]:
    name = event["stage"]
    if name not in ("route", "merge"):
        raise ValueError(f"merge does not run {name!r}")
    if common.killswitch(params).is_paused():
        return outcome("paused")
    ref = ItemRef.from_event(event["item"])
    merged = get_fields(table, ref.pk, MERGE)
    if merged.get("execution") == ref.execution and merged.get("sha"):
        return outcome("merged", pr=merged.get("pr"))
    approvers = params.approvers()
    bench = in_bench(params, ref.repo_id)
    if name == "route":
        return stage.route(
            dict(event["item"]),
            table,
            gh(),
            reviewers=approvers,
            now=now(),
            bench=bench,
        )
    return stage.merge(
        dict(event["item"]),
        table,
        gh(),
        allowlist=approvers,
        now=now(),
        bench=bench,
    )


def in_bench(params: Any, repo_id: int) -> bool:
    """Whether ``repo_id`` is in ``models.bench_repos`` (bench mode)."""
    repos = params.models().get("bench_repos")
    if not isinstance(repos, list):
        return False
    return any(
        isinstance(r, int) and not isinstance(r, bool) and r == repo_id
        for r in repos
    )


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    secrets = common.secrets("merge")
    result = run(
        event,
        table=common.table(),
        gh=lambda: common.github(event["item"], secrets),
        params=common.params(),
    )
    common.log("merge", **common.stage_keys(event), outcome=result)
    return common.plain(result)
