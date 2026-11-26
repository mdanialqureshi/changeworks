"""The deployed factory, as a bench pass drives it (AWS and ``gh``).

:class:`LiveFactory` implements :class:`changeworks.bench.run.Factory`
over the operator's AWS session (``aws login``) and ``gh`` login, like
``cloud-check``. The pass writes: holdout sets, issues, their comments
and label, the ``models`` parameter (bench mode, put back afterwards);
it closes each draft PR, deletes its branch and closes the issue.

Rules decided here (the design is silent):

- **Preflight** (:func:`preflight`, reads only): the table exists, the
  state machine exists with nothing running (concurrency 1: the pass's
  items are the only ones), ``/changeworks/pause`` is not ``true``, the
  repo has a readiness record. Any failure stops the pass before it
  writes anything.
- **The branch** of a run is ``changeworks/issue-<issue>-<n>`` (``n``
  the execution's last part), as publish names it.
- **A task with no ``holdout/``** (the bench's refusals and asks) seeds
  nothing: verify never runs for it.
- A **missing ``models`` parameter** is refused, never created: the
  stack owns it.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol

from changeworks.bench.tasks import Task
from changeworks.labels import CANDIDATE
from changeworks.ops.cloudcheck import (
    MODELS_PARAM,
    PAUSE_PARAM,
    GhCli,
    stages_from_history,
)
from changeworks.state.holdouts import HoldoutSet, build_set, items

HOLDOUT_PREFIX = "holdout/"


class BenchGitHub(Protocol):
    def repo_id(self, repo: str) -> int: ...
    def create_issue(self, repo: str, title: str, body: str) -> int: ...
    def add_label(self, repo: str, issue: int, label: str) -> None: ...
    def comment(self, repo: str, issue: int, body: str) -> None: ...
    def close_issue(self, repo: str, issue: int) -> None: ...
    def open_pull(self, repo: str, branch: str) -> int | None: ...
    def close_pull(self, repo: str, number: int) -> None: ...
    def delete_branch(self, repo: str, branch: str) -> None: ...
    def default_head(self, repo: str) -> str: ...
    def get_variable(self, repo: str, name: str) -> str | None: ...


class GhBench(GhCli):
    """:class:`BenchGitHub` through ``gh api``."""

    def default_head(self, repo: str) -> str:
        branch = self._api(f"repos/{repo}")["default_branch"]
        return str(self._api(f"repos/{repo}/commits/{branch}")["sha"])


class Table(Protocol):
    def get(self, pk: str, sk: str) -> dict[str, Any] | None: ...
    def put(self, item: dict[str, Any], **kwargs: Any) -> None: ...
    def scan(self) -> list[dict[str, Any]]: ...


def prefixed(held: HoldoutSet, prefix: str = HOLDOUT_PREFIX) -> HoldoutSet:
    """The set with every path and ID under ``prefix``."""
    return HoldoutSet(
        tests={prefix + k: v for k, v in held.tests.items()},
        ids=tuple(prefix + i for i in held.ids),
    )


def with_bench(models: str, repo_id: int) -> str:
    """The ``models`` JSON with ``repo_id`` in ``bench_repos``."""
    data = json.loads(models) if models.strip() else {}
    if not isinstance(data, dict):
        raise ValueError(f"{MODELS_PARAM} is not a JSON object")  # noqa: TRY004
    repos = data.get("bench_repos")
    repos = (
        [r for r in repos if isinstance(r, int)]
        if isinstance(repos, list)
        else []
    )
    data["bench_repos"] = sorted({*repos, repo_id})
    return json.dumps(data, sort_keys=True)


def with_docs_escapes(models: str, escapes: int) -> str:
    data = json.loads(models) if models.strip() else {}
    data["bench_docs_escapes"] = int(escapes)
    return json.dumps(data, sort_keys=True)


def preflight(
    session: Any, table: Table | None, machine: str, repo_id: int
) -> list[str]:
    """What stops a pass from starting (empty when it may start)."""
    problems = []
    if table is None:
        return ["no table: nothing deployed (make deploy)"]
    sfn = session.client("stepfunctions")
    try:
        running = sfn.list_executions(
            stateMachineArn=machine, statusFilter="RUNNING"
        )["executions"]
        if running:
            problems.append(
                f"{len(running)} execution(s) running: wait, or stop them"
            )
    except sfn.exceptions.StateMachineDoesNotExist:
        problems.append("no changeworks-item state machine")
    ssm = session.client("ssm")
    try:
        paused = ssm.get_parameter(Name=PAUSE_PARAM)["Parameter"]["Value"]
        if paused.strip().lower() == "true":
            problems.append("the factory is paused (changeworks resume)")
    except ssm.exceptions.ParameterNotFound:
        pass
    if not table.get(f"READY#{repo_id}", "LATEST"):
        problems.append(
            f"no readiness record for repo {repo_id} "
            "(scripts/seed_readiness.py)"
        )
    return problems


@dataclass
class LiveFactory:
    session: Any
    gh: BenchGitHub
    repo: str
    table: Table
    machine: str
    repo_id: int
    now: Any = field(default=lambda: datetime.now(UTC))
    models_before: str | None = None

    @property
    def _sfn(self) -> Any:
        return self.session.client("stepfunctions")

    @property
    def _ssm(self) -> Any:
        return self.session.client("ssm")

    def _arn(self, execution: str) -> str:
        base = self.machine.replace(":stateMachine:", ":execution:")
        return f"{base}:{execution}"

    # bench mode ----------------------------------------------------------

    def enable_bench(self) -> None:
        current = self._ssm.get_parameter(Name=MODELS_PARAM)["Parameter"][
            "Value"
        ]
        self.models_before = str(current)
        self._put(with_bench(self.models_before, self.repo_id))

    def restore(self, docs_escapes: int | None = None) -> str:
        if self.models_before is None:
            return "models untouched"
        value = self.models_before
        if docs_escapes is not None:
            value = with_docs_escapes(value, docs_escapes)
        self._put(value)
        self.models_before = None
        return "models restored" + (
            f", bench_docs_escapes={docs_escapes}"
            if docs_escapes is not None
            else ""
        )

    def _put(self, value: str) -> None:
        self._ssm.put_parameter(
            Name=MODELS_PARAM, Value=value, Type="String", Overwrite=True
        )

    # the Factory protocol ----------------------------------------------

    def main_sha(self) -> str:
        return self.gh.default_head(self.repo)

    def seed_holdouts(self, task: Task) -> int:
        if not task.holdout_dir.is_dir():
            return 0  # a refusal or ask: verify never runs
        held = prefixed(build_set(task.holdout_dir))
        for item in items(held, self.repo_id, task.meta.base_sha, self.now()):
            self.table.put(item)
        return len(held.ids)

    def file(self, task: Task) -> int:
        issue = self.gh.create_issue(self.repo, task.title, task.body)
        for comment in task.comments:
            self.gh.comment(self.repo, issue, comment.body)
        self.gh.add_label(self.repo, issue, CANDIDATE)
        return issue

    def find(self, issue: int) -> str | None:
        prefix = f"W-{self.repo_id}-{issue}-"
        pages = self._sfn.get_paginator("list_executions").paginate(
            stateMachineArn=self.machine
        )
        for page in pages:
            for execution in page["executions"]:
                if execution["name"].startswith(prefix):
                    return str(execution["name"])
        return None

    def state(self, execution: str) -> tuple[str, list[str]]:
        sfn = self._sfn
        arn = self._arn(execution)
        status = str(sfn.describe_execution(executionArn=arn)["status"])
        events: list[dict[str, Any]] = []
        token: str | None = None
        while True:
            kwargs: dict[str, Any] = {"executionArn": arn, "maxResults": 1000}
            if token:
                kwargs["nextToken"] = token
            page = sfn.get_execution_history(**kwargs)
            events += page["events"]
            token = page.get("nextToken")
            if not token:
                break
        return status, [s.name for s in stages_from_history(events, 0.0)]

    def reply(self, issue: int, text: str) -> None:
        self.gh.comment(self.repo, issue, text)

    def approve(self, issue: int, execution: str) -> str | None:
        spec = self.table.get(f"ITEM#{self.repo_id}#{issue}", "SPEC") or {}
        if spec.get("execution") != execution or not spec.get("spec8"):
            return None
        self.gh.comment(
            self.repo, issue, f"/changeworks approve {spec['spec8']}"
        )
        return str(spec["spec8"])

    def rows(self, issue: int, execution: str) -> dict[str, dict]:
        record = self.table.get(f"RUN#{execution}", "RECORD") or {}
        merge = self.table.get(f"ITEM#{self.repo_id}#{issue}", "MERGE") or {}
        if merge.get("execution") != execution:
            merge = {}
        return {"RECORD": record, "MERGE": merge}

    def stop(self, execution: str) -> None:
        arn = self._arn(execution)
        sfn = self._sfn
        if sfn.describe_execution(executionArn=arn)["status"] == "RUNNING":
            sfn.stop_execution(
                executionArn=arn, error="bench", cause="bench stopped it"
            )

    def tidy(self, issue: int, execution: str | None) -> list[str]:
        notes = []
        steps = []
        if execution:
            branch = (
                f"changeworks/issue-{issue}-{execution.rsplit('-', 1)[-1]}"
            )
            steps.append(("pull request", lambda: self._close(branch)))
        steps.append(
            (
                "issue",
                lambda: self.gh.close_issue(self.repo, issue) or "closed",
            )
        )
        for name, step in steps:
            try:
                notes.append(f"{name} {step()}")
            except Exception as exc:  # noqa: BLE001 - later steps still run
                notes.append(f"{name} FAILED ({type(exc).__name__})")
        return notes

    def _close(self, branch: str) -> str:
        number = self.gh.open_pull(self.repo, branch)
        if number is not None:
            self.gh.close_pull(self.repo, number)
        self.gh.delete_branch(self.repo, branch)
        return "closed, branch deleted" if number else "none, branch deleted"

    def items(self) -> list[dict[str, Any]]:
        return self.table.scan()
