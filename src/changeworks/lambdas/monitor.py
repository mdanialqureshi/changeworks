"""The escape monitor: daily, on an EventBridge schedule (DESIGN §2.1,
§2.2 step 11, §2.3 "Earned autonomy").

For each repo ingress has seen (``REPO#<repoId>`` / ``INSTALL``):

1. read the merged PRs into the default branch (as the App, ``read``);
2. mark an escape on each factory merge (``REPO#`` / ``MERGE#<pr>``)
   that a later merged PR reverts (``Reverts owner/repo#<pr>``) or names
   as ``regression-of #<pr>`` within the 14-day escape watch;
3. :func:`~changeworks.state.autonomy.enforce` (revoke on an escape,
   readiness below L3 or a new fingerprint), then
   :func:`~changeworks.state.autonomy.earn_docs`;
4. write ``REPO#<repoId>`` / ``AUTONOMY`` when it changed.

Rules decided here (the design is silent):

- **Fingerprint now**: engine ``claude-code``, ``models.default``
  (``claude-haiku-5-5`` if unset), the SHA-256 of the implement prompt
  preface (:data:`changeworks.jobs.prepare.PROMPT_PREFACE`) and the
  ledger route (``models.route``).
- **Readiness** is ``READY#<repoId>`` / ``LATEST``'s level; none is 0
  (below L3, so nothing is earned and anything earned is revoked).
- **Bench evidence** is ``models.bench_docs_escapes`` (an int written by
  the bench run); absent means no bench result, which never earns.
- **Paused**: revocations still apply; nothing is earned.
- **One repo's failure** (GitHub unreachable, a bad record) is logged
  by type and the other repos still run; the result lists it.

Two alarm metrics (§2.7), sent only when non-zero:

- ``AutonomyRevoked``: repos whose ``auto_merge`` was not empty before
  this run and is empty after it. A supervised repo's count restarting
  (a repo below L3 is "revoked" again every day) is not a revocation of
  anything earned, so it is not counted.
- ``ApprovalsWaiting``: human approvals (Gate 1 and Gate 2) waiting more
  than 3 days. The state machine's ``RUNNING`` executions are the list of
  open items (the execution name is ``W-<repoId>-<issue>-<n>``); for
  each, the gate's ``TOKEN#gate1`` / ``TOKEN#gate2`` row counts if it
  still holds a token for that execution and its ``waiting_since`` is
  more than 3 days old. ``needs_info`` waits for the issue's author, not
  an approver, and ``ci`` for repo CI, so neither counts. The monitor
  runs daily, so an approval is reported between 3 and 4 days old.
  If the executions cannot be listed, the result says so and nothing
  is sent for this metric.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping
from datetime import datetime, timedelta
from typing import Any

from pydantic import ValidationError

from changeworks.jobs.prepare import PROMPT_PREFACE
from changeworks.lambdas import common
from changeworks.lambdas.ledger import route_of
from changeworks.providers.anthropic import DEFAULT_MODEL
from changeworks.stages import (
    AUTONOMY,
    LATEST,
    get_fields,
    iso,
    item_pk,
    ready_pk,
    repo_pk,
    token_sk,
    update,
)
from changeworks.state.autonomy import (
    ESCAPE_WATCH,
    Fingerprint,
    Merge,
    RepoAutonomy,
    earn_docs,
    enforce,
)
from changeworks.state.table import TableLike

INSTALL = "INSTALL"
ENGINE = "claude-code"
#: The human approval gates (§2.3) and how long one may wait unreported.
APPROVAL_GATES = ("gate1", "gate2")
APPROVAL_STALE = timedelta(days=3)
_EXECUTION = re.compile(r"W-(\d+)-(\d+)-\d+")


def fingerprint(params: Any) -> Fingerprint:
    models = params.models()
    return Fingerprint(
        engine=ENGINE,
        model_id=str(models.get("default") or DEFAULT_MODEL),
        prompt_hash=common.sha256(PROMPT_PREFACE),
        billing_route=route_of(params),
    )


def repo_items(table: Any) -> list[Mapping[str, Any]]:
    """Every ``REPO#`` item, read partition by partition.

    The monitor never scans: a scan would also read ``HOLDOUT#``, which
    IAM keeps from every function but holdout-fetch.
    """
    from changeworks.lambdas.ingress import REPOS

    items: list[Mapping[str, Any]] = []
    for row in table.query(REPOS):
        items.extend(table.query(f"REPO#{row['sk']}"))
    return items


def run(
    *,
    table: TableLike,
    scan: Callable[[], Iterable[Mapping[str, Any]]],
    gh: Callable[[Mapping[str, Any]], Any],
    params: Any,
    now: Callable[[], datetime] = common.utc_now,
    running: Callable[[], Iterable[str]] | None = None,
    metric: Callable[..., Any] = common.emit,
) -> dict[str, Any]:
    """Check every repo, then send the alarm metrics.

    ``running`` lists the names of the state machine's running
    executions; without it, approvals are not checked.
    """
    when = now()
    paused = common.killswitch(params).is_paused()
    current = fingerprint(params)
    bench = params.models().get("bench_docs_escapes")
    bench = bench if isinstance(bench, int) and bench >= 0 else None
    repos: dict[int, dict[str, Any]] = {}
    merges: dict[int, dict[int, dict[str, Any]]] = {}
    for item in scan():
        pk, sk = str(item.get("pk", "")), str(item.get("sk", ""))
        if not pk.startswith("REPO#"):
            continue
        try:
            repo_id = int(pk.removeprefix("REPO#"))
        except ValueError:
            continue
        if sk == INSTALL:
            repos[repo_id] = dict(item)
        elif sk.startswith("MERGE#") and sk[6:].isdigit():
            merges.setdefault(repo_id, {})[int(sk[6:])] = dict(item)
    done: dict[str, Any] = {}
    for repo_id, install in sorted(repos.items()):
        try:
            done[str(repo_id)] = _repo(
                table,
                repo_id,
                install,
                merges.get(repo_id, {}),
                gh,
                current,
                bench,
                paused,
                when,
            )
        except Exception as exc:  # noqa: BLE001 - the others still run
            done[str(repo_id)] = {"error": type(exc).__name__}
    result: dict[str, Any] = {"repos": done}
    values: dict[str, int] = {}
    lost = sum(1 for r in done.values() if r.get("auto_merge_lost"))
    if lost:
        values["AutonomyRevoked"] = lost
    if running is not None:
        try:
            waiting = approvals_waiting(table, running(), when)
        except Exception as exc:  # noqa: BLE001 - the escapes still count
            result["approvals_waiting"] = {"error": type(exc).__name__}
        else:
            result["approvals_waiting"] = waiting
            if waiting:
                values["ApprovalsWaiting"] = waiting
    if values:
        metric(values)
    return result


def approvals_waiting(
    table: TableLike, executions: Iterable[str], when: datetime
) -> int:
    """Gate 1 and Gate 2 waits older than :data:`APPROVAL_STALE`.

    ``executions`` are running execution names; only a token row that
    still holds a token for that same execution counts (an answered
    gate drops its token; an older execution's row names another).
    """
    count = 0
    for name in executions:
        match = _EXECUTION.fullmatch(str(name))
        if match is None:
            continue
        pk = item_pk(int(match[1]), int(match[2]))
        for gate in APPROVAL_GATES:
            held = get_fields(table, pk, token_sk(gate))
            if held.get("execution") != name or not held.get("token"):
                continue
            try:
                since = datetime.fromisoformat(str(held.get("waiting_since")))
                stale = when - since > APPROVAL_STALE
            except TypeError, ValueError:
                continue  # no usable waiting_since: not counted
            count += stale
    return count


def running_executions(sfn: Any, machine_arn: str) -> Iterable[str]:
    """The names of the machine's ``RUNNING`` executions."""
    pages = sfn.get_paginator("list_executions").paginate(
        stateMachineArn=machine_arn, statusFilter="RUNNING"
    )
    for page in pages:
        for execution in page.get("executions", []):
            yield str(execution["name"])


def _repo(
    table: TableLike,
    repo_id: int,
    install: Mapping[str, Any],
    ours: dict[int, dict[str, Any]],
    gh: Callable[[Mapping[str, Any]], Any],
    current: Fingerprint,
    bench: int | None,
    paused: bool,
    when: datetime,
) -> dict[str, Any]:
    keys = {
        "repo_id": repo_id,
        "repo": install.get("repo"),
        "installation": int(install.get("installation") or 0),
    }
    escapes: list[int] = []
    if ours:
        client = gh(keys)
        for pull in client.list_merged_pulls(client.default_branch()):
            for target in (pull.reverts, pull.regression_of):
                held = ours.get(target) if target else None
                if held is None or held.get("escape"):
                    continue
                merged_at = datetime.fromisoformat(str(held["merged_at"]))
                if (
                    merged_at <= pull.merged_at
                    and pull.merged_at - merged_at <= ESCAPE_WATCH
                ):
                    held["escape"] = True
                    escapes.append(int(target))
                    update(
                        table,
                        repo_pk(repo_id),
                        f"MERGE#{int(target):08d}",
                        escape=True,
                        escape_pr=pull.number,
                        escape_at=iso(when),
                    )
    history = []
    for held in ours.values():
        try:
            history.append(Merge.model_validate(held))
        except ValidationError:
            continue
    stored = get_fields(table, repo_pk(repo_id), AUTONOMY)
    try:
        state = RepoAutonomy.model_validate(stored) if stored else None
    except ValidationError:
        state = None
    before = state
    if state is None:
        state = RepoAutonomy.start(str(repo_id), current, when)
    level = get_fields(table, ready_pk(repo_id), LATEST).get("level")
    readiness = int(level) if level is not None else 0
    escaped = any(
        m.escape and m.merged_at > state.counting_since for m in history
    )
    state = enforce(
        state,
        fingerprint=current,
        readiness=readiness,
        escape=escaped,
        now=when,
    )
    if not paused:
        state = earn_docs(state, history, bench, when)
    if state != before:
        table.put(
            {
                "pk": repo_pk(repo_id),
                "sk": AUTONOMY,
                **state.model_dump(mode="json"),
                "checked_at": iso(when),
            }
        )
    return {
        "escapes": escapes,
        "auto_merge": list(state.auto_merge),
        "auto_merge_lost": bool(
            before is not None and before.auto_merge and not state.auto_merge
        ),
        "revoked": str(state.revoked_reason)
        if state.revoked_reason and state != before
        else None,
    }


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    secrets = common.secrets("monitor")
    table = common.table()
    machine = common.require("STATE_MACHINE")
    result = run(
        table=table,
        scan=lambda: repo_items(table),
        gh=lambda keys: common.github(keys, secrets),
        params=common.params(),
        running=lambda: running_executions(
            common.client("stepfunctions"), machine
        ),
    )
    common.log("monitor", **result)
    return result
