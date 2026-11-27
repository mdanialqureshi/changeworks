"""`changeworks cloud-check`: one fixture item through the deployed stack.

DESIGN §2.8 ("cloud-check": a fixture item through the deployed stack and
a real dispatched run, ``ENGINE=scripted``, $0), §4 (the scripted engine),
README "Getting started" step 5. It is the first thing run after
``make deploy`` and at every checkpoint.

What it does, in order:

1. **Preflight** (reads only): the ``Changeworks`` stack's ``TableName``
   output; the state machine ``changeworks-item`` exists and has no
   running execution; ``/changeworks/pause`` is ``false``; the operator's
   ``gh`` login is on ``/changeworks/approvers`` (ingress refuses a
   ``factory:candidate`` label from anyone else); the demo repo
   has a readiness record at L2 or above (``READY#<repoId>``/``LATEST``),
   a holdout set (``HOLDOUT#<repoId>``/``SET#LATEST``) and no earned
   autonomy (``REPO#<repoId>``/``AUTONOMY`` ``auto_merge`` empty).
2. **Force $0**: ``models.route`` is set to ``plan`` and the repo
   variable ``CHANGEWORKS_ENGINE`` to ``scripted``; both are put back as
   they were afterwards.
3. **Start**: a fixture issue is opened in the demo repo with the
   operator's own ``gh`` and labelled ``factory:candidate``, so GitHub
   sends the real, signed webhook to the real ingress.
4. **Follow**: the execution ``W-<repoId>-<issue>-<n>`` is found and its
   history read until it ends, printing each state entered with the
   seconds since the start.
5. **Answer the gates as the operator**: Gate 1 with ``/changeworks
   approve <spec8>`` (``spec8`` from ``ITEM#<repoId>#<issue>``/``SPEC``);
   Gate 2 with ``/changeworks refuse``.
6. **Judge**: the execution succeeded, visited every stage up to Gate 2
   (:data:`EXPECTED`), and ``RUN#<execution>``/``RECORD`` says
   ``refused_at_gate2`` with ``paid_usd`` 0, billing mode
   ``subscription`` only and engines ``["scripted"]`` only.
7. **Clean up**, always (``finally``): stop the execution if it is still
   running, close the fixture PR and delete its branch, close the issue,
   restore ``models`` and the repo variable.

Rules decided here (the design is silent):

- **Refuse at Gate 2, never merge.** The demo repo is public and its
  ``main`` is real; a fixture change merged there would have to be
  reverted, and an escape would revoke autonomy. Everything up to the
  merge call runs live; merge itself is covered by ``replay`` and M5's
  live test. For the same reason a repo with earned autonomy is refused
  in preflight: ``AutoOrGate`` could auto-merge without asking anyone.
- **Check, never seed.** Missing readiness or holdouts fail preflight
  with the script that seeds them (``scripts/seed_readiness.py``,
  ``scripts/seed_holdouts.py``); cloud-check writes no factory rows.
- **The operator must be an approver**: cloud-check labels the fixture
  and answers both gates as the operator, and ingress drops all three
  from a login not on ``/changeworks/approvers`` (a fresh deploy holds
  ``[]``). Without this check the run would open an issue and then wait
  out its whole timeout for an execution that never starts. Logins
  compare as ``gates._who`` compares them: trimmed, case-folded.
- **The factory must be idle**: a running execution fails preflight, so
  concurrency 1 holds and the fixture is the only thing in the history.
- **Needs-info is a failure**: the fixture issue is complete, so a
  ``WaitInfo`` state means triage is wrong; nothing is answered.
- **The only writes** are the issue, its label and two comments (as
  the operator), the ``models`` parameter and one repo variable, each
  undone in cleanup. A parameter or variable that did not exist before
  is deleted afterwards; ``models`` is created by the stack, so it
  always exists.
- **Time** is the whole run's budget (``timeout_s``, 45 minutes by
  default: one implement run, one verify run, two think runs and repo
  CI); on timeout the execution is stopped and the check fails.
- **Polling** every ``poll_s`` seconds (15), through injected ``clock``
  and ``sleep``, so the tests run on a fake clock.
- **The fixture asks for a new file** (``cloud-check.md``), not an
  edit: the demo repo's contents are not the factory's to know, and a
  patch that only adds a file applies to any base tree. The file sits
  at the repo root, not under ``docs/``: a repo whose own check insists
  that every ``docs/*.md`` page is linked from an index (the demo repo's
  docs test does) would fail verify on a new docs page, and any ``.md``
  is still a docs path (``contract.is_docs_path``). The answers to
  it (triage, spec draft, patch, review) ship with the job code in
  ``changeworks/jobs/recorded/cloud-check/`` and are replayed by
  :mod:`changeworks.jobs.scripted`, which refuses any other issue.
- **Scripted, or it failed**: the record's engines must be exactly
  ``["scripted"]``. A ``claude-code`` engine there means the workflow
  ran Claude Code despite ``CHANGEWORKS_ENGINE=scripted`` (on the plan
  route that is still $0, so ``paid_usd`` alone would not show it).
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Protocol

from changeworks.state.dynamo import DynamoTable

STACK = "Changeworks"
TABLE_OUTPUT = "TableName"
MACHINE_NAME = "changeworks-item"
PREFIX = "/changeworks"
PAUSE_PARAM = f"{PREFIX}/pause"
APPROVERS_PARAM = f"{PREFIX}/approvers"
MODELS_PARAM = f"{PREFIX}/models"
ENGINE_VAR = "CHANGEWORKS_ENGINE"
SCRIPTED = "scripted"
LABEL = "factory:candidate"
MIN_READINESS = 2
TIMEOUT_S = 45 * 60
POLL_S = 15

FIXTURE_TITLE = "cloud-check: add cloud-check.md"
FIXTURE_BODY = """\
### Files

cloud-check.md

### What is missing

Nothing in docs/ says what `changeworks cloud-check` does to this
repository.

### Expected

A new page, cloud-check.md, headed "Cloud check", says in one
paragraph what the check does. No other file changes.

_Opened by `changeworks cloud-check`: a fixture item, run with the
scripted engine on the plan route ($0). It is refused at Gate 2 and
closed._
"""

#: The states a healthy fixture item enters, in order, up to Gate 2.
EXPECTED: tuple[str, ...] = (
    "Intake",
    "Triage",
    "Reserve",
    "Spec",
    "Draft",
    "Gate1",
    "Implement",
    "Verify",
    "Review",
    "Publish",
    "CiWait",
    "AutoOrGate",
    "Gate2",
    "Record",
)


# --- the operator's GitHub ---------------------------------------------------


class OperatorGitHub(Protocol):
    """What cloud-check does on GitHub, as the signed-in operator."""

    def login(self) -> str: ...
    def repo_id(self, repo: str) -> int: ...
    def create_issue(self, repo: str, title: str, body: str) -> int: ...
    def add_label(self, repo: str, issue: int, label: str) -> None: ...
    def comment(self, repo: str, issue: int, body: str) -> None: ...
    def close_issue(self, repo: str, issue: int) -> None: ...
    def get_variable(self, repo: str, name: str) -> str | None: ...
    def set_variable(self, repo: str, name: str, value: str) -> None: ...
    def delete_variable(self, repo: str, name: str) -> None: ...
    def open_pull(self, repo: str, branch: str) -> int | None: ...
    def close_pull(self, repo: str, number: int) -> None: ...
    def delete_branch(self, repo: str, branch: str) -> None: ...


#: run(argv) -> (exit code, stdout+stderr), like ``ops.doctor.Runner``.
Runner = Callable[[Sequence[str]], tuple[int, str]]


class GhError(RuntimeError):
    """``gh`` failed; the message names the call, never a token."""


class GhCli:
    """:class:`OperatorGitHub` through ``gh api`` (the operator's login)."""

    def __init__(self, run: Runner) -> None:
        self.run = run

    def _api(
        self, path: str, *fields: str, method: str = "GET", ok404=False
    ) -> Any:
        argv = ["gh", "api", "-X", method, path]
        for value in fields:
            argv += ["-f", value]
        code, text = self.run(argv)
        if code != 0:
            if ok404 and "404" in text:
                return None
            raise GhError(f"gh api {method} {path} exited {code}")
        return json.loads(text) if text.strip() else None

    def login(self) -> str:
        return str(self._api("user")["login"])

    def repo_id(self, repo: str) -> int:
        return int(self._api(f"repos/{repo}")["id"])

    def create_issue(self, repo: str, title: str, body: str) -> int:
        data = self._api(
            f"repos/{repo}/issues",
            f"title={title}",
            f"body={body}",
            method="POST",
        )
        return int(data["number"])

    def add_label(self, repo: str, issue: int, label: str) -> None:
        self._api(
            f"repos/{repo}/issues/{issue}/labels",
            f"labels[]={label}",
            method="POST",
        )

    def comment(self, repo: str, issue: int, body: str) -> None:
        self._api(
            f"repos/{repo}/issues/{issue}/comments",
            f"body={body}",
            method="POST",
        )

    def close_issue(self, repo: str, issue: int) -> None:
        self._api(
            f"repos/{repo}/issues/{issue}",
            "state=closed",
            "state_reason=not_planned",
            method="PATCH",
        )

    def get_variable(self, repo: str, name: str) -> str | None:
        data = self._api(f"repos/{repo}/actions/variables/{name}", ok404=True)
        return None if data is None else str(data["value"])

    def set_variable(self, repo: str, name: str, value: str) -> None:
        if self.get_variable(repo, name) is None:
            self._api(
                f"repos/{repo}/actions/variables",
                f"name={name}",
                f"value={value}",
                method="POST",
            )
        else:
            self._api(
                f"repos/{repo}/actions/variables/{name}",
                f"value={value}",
                method="PATCH",
            )

    def delete_variable(self, repo: str, name: str) -> None:
        self._api(
            f"repos/{repo}/actions/variables/{name}",
            method="DELETE",
            ok404=True,
        )

    def open_pull(self, repo: str, branch: str) -> int | None:
        owner = repo.split("/")[0]
        rows = self._api(
            f"repos/{repo}/pulls?state=open&head={owner}:{branch}"
        )
        return int(rows[0]["number"]) if rows else None

    def close_pull(self, repo: str, number: int) -> None:
        self._api(
            f"repos/{repo}/pulls/{number}", "state=closed", method="PATCH"
        )

    def delete_branch(self, repo: str, branch: str) -> None:
        self._api(
            f"repos/{repo}/git/refs/heads/{branch}",
            method="DELETE",
            ok404=True,
        )


# --- results -----------------------------------------------------------------


@dataclass(frozen=True)
class Stage:
    """One state the execution entered, seconds after the check started."""

    name: str
    at: float
    seconds: float | None = None  # until the next state; None if last


@dataclass
class CloudCheckResult:
    """What cloud-check saw; ``ok`` only when every check held."""

    preflight: list[tuple[str, bool, str]] = field(default_factory=list)
    stages: list[Stage] = field(default_factory=list)
    execution: str | None = None
    status: str | None = None
    problems: list[str] = field(default_factory=list)
    cleanup: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.problems and all(ok for _, ok, _ in self.preflight)

    def summary(self) -> str:
        lines = [
            f"{'ok  ' if ok else 'FAIL'} preflight {name}: {detail}"
            for name, ok, detail in self.preflight
        ]
        for stage in self.stages:
            took = "" if stage.seconds is None else f" ({stage.seconds:.0f}s)"
            lines.append(f"     {stage.at:6.0f}s  {stage.name}{took}")
        if self.execution:
            lines.append(f"execution {self.execution}: {self.status}")
        lines += [f"FAIL {p}" for p in self.problems]
        lines += [f"     cleanup: {c}" for c in self.cleanup]
        lines.append(
            "cloud-check: green" if self.ok else "cloud-check: FAILED"
        )
        return "\n".join(lines)


class CheckFailed(Exception):
    """Stop the check here; the message is the problem."""


# --- pure helpers ------------------------------------------------------------


def stages_from_history(
    events: Sequence[dict[str, Any]], start: float
) -> list[Stage]:
    """Each ``*StateEntered`` event as a :class:`Stage` with durations."""
    entered: list[tuple[str, float]] = []
    for event in events:
        if not str(event.get("type", "")).endswith("StateEntered"):
            continue
        details = event.get("stateEnteredEventDetails") or {}
        stamp = event.get("timestamp")
        at = stamp.timestamp() if hasattr(stamp, "timestamp") else stamp
        entered.append((str(details.get("name")), float(at or start) - start))
    stages = []
    for i, (name, at) in enumerate(entered):
        nxt = entered[i + 1][1] if i + 1 < len(entered) else None
        stages.append(Stage(name, at, None if nxt is None else nxt - at))
    return stages


def missing_stages(seen: Sequence[str]) -> list[str]:
    """The :data:`EXPECTED` states not entered, in order."""
    names = set(seen)
    return [name for name in EXPECTED if name not in names]


def approver_check(raw: str | None, login: str) -> tuple[bool, str]:
    """Is ``login`` on the ``approvers`` JSON ``raw``? (ok, detail).

    Compared trimmed and case-folded, as ``gates._who`` does. A failing
    detail ends with the ``aws ssm put-parameter`` that fixes it: the
    logins already listed plus ``login``.
    """
    listed: list[str] = []
    problem = None
    if raw is None:
        problem = f"{APPROVERS_PARAM} is missing"
    else:
        try:
            value = json.loads(raw) if raw.strip() else []
        except json.JSONDecodeError:
            value = None
        if not isinstance(value, list) or not all(
            isinstance(v, str) for v in value
        ):
            problem = f"{APPROVERS_PARAM} is not a JSON list of logins"
        else:
            listed = [v.strip() for v in value if v.strip()]
    if problem is None:
        allowed = {name.casefold() for name in listed}
        if login.strip().casefold() in allowed:
            return True, f"{login} is on {APPROVERS_PARAM}"
        problem = (
            f"{login} is not on {APPROVERS_PARAM} {json.dumps(listed)}, "
            "so ingress would refuse the fixture's label"
        )
    fixed = json.dumps([*listed, login.strip()])
    return False, (
        f"{problem}: aws ssm put-parameter --name {APPROVERS_PARAM} "
        f"--type String --overwrite --value '{fixed}'"
    )


def with_plan_route(models: str) -> str:
    """The ``models`` JSON with ``route`` forced to ``plan``."""
    data = json.loads(models) if models.strip() else {}
    if not isinstance(data, dict):
        raise CheckFailed(f"{MODELS_PARAM} is not a JSON object")
    data["route"] = "plan"
    return json.dumps(data, sort_keys=True)


def record_problems(record: dict[str, Any]) -> list[str]:
    """What is wrong with the fixture's ``RECORD`` row, if anything."""
    if not record:
        return ["no RUN#/RECORD row: the Record stage did not write"]
    problems = []
    if record.get("stop") != "refused_at_gate2":
        problems.append(
            f"stop is {record.get('stop')!r}, not refused_at_gate2"
        )
    if Decimal(str(record.get("paid_usd") or 0)) != 0:
        problems.append(f"paid_usd is {record.get('paid_usd')}, not 0")
    modes = set(record.get("billing_modes") or [])
    if modes - {"subscription"}:
        problems.append(f"billing modes {sorted(modes)}, not subscription")
    engines = sorted(set(record.get("engines") or []))
    if engines != [SCRIPTED]:
        problems.append(
            f"engines {engines}, not ['scripted']: the workflow did not "
            f"run the scripted engine (is {ENGINE_VAR} honoured?)"
        )
    return problems


# --- the check ---------------------------------------------------------------


@dataclass
class _Run:
    """What cleanup must undo."""

    issue: int | None = None
    execution_arn: str | None = None
    branch: str | None = None
    models_before: str | None = None
    engine_before: str | None = None
    engine_set: bool = False


def cloud_check(
    session: Any,
    gh: OperatorGitHub,
    *,
    repo: str,
    table_name: str | None = None,
    clock: Callable[[], float] = time.time,
    sleep: Callable[[float], Any] = time.sleep,
    timeout_s: float = TIMEOUT_S,
    poll_s: float = POLL_S,
    out: Callable[[str], Any] = print,
) -> CloudCheckResult:
    """Push one fixture item through the stack; see the module docstring.

    ``repo`` is the demo repo (``owner/name``) where the App is installed
    and ``changeworks.yml`` lives. ``table_name`` overrides the stack's
    ``TableName`` output.
    """
    result = CloudCheckResult()
    run = _Run()
    start = clock()
    sfn = session.client("stepfunctions")
    ssm = session.client("ssm")
    try:
        ctx = _preflight(session, gh, repo, table_name, result)
        if not result.ok:
            return result
        run.models_before = _param(ssm, MODELS_PARAM) or "{}"
        _put(ssm, MODELS_PARAM, with_plan_route(run.models_before))
        run.engine_before = gh.get_variable(repo, ENGINE_VAR)
        gh.set_variable(repo, ENGINE_VAR, SCRIPTED)
        run.engine_set = True
        out(f"route forced to plan; {ENGINE_VAR}={SCRIPTED}")

        run.issue = gh.create_issue(repo, FIXTURE_TITLE, FIXTURE_BODY)
        gh.add_label(repo, run.issue, LABEL)
        out(f"opened {repo}#{run.issue} and labelled it {LABEL}")
        deadline = start + timeout_s
        prefix = f"W-{ctx['repo_id']}-{run.issue}-"
        run.execution_arn = _find_execution(
            sfn, ctx["machine"], prefix, deadline, clock, sleep, poll_s
        )
        result.execution = run.execution_arn.rsplit(":", 1)[-1]
        run.branch = (
            f"changeworks/issue-{run.issue}-"
            + result.execution.rsplit("-", 1)[-1]
        )
        out(f"execution {result.execution}")
        result.status = _follow(
            sfn,
            gh,
            ctx["table"],
            repo,
            run,
            ctx["repo_id"],
            result,
            start=start,
            deadline=deadline,
            clock=clock,
            sleep=sleep,
            poll_s=poll_s,
            out=out,
        )
        _judge(ctx["table"], result)
    except CheckFailed as exc:
        result.problems.append(str(exc))
    finally:
        _cleanup(sfn, ssm, gh, repo, run, result)
    return result


def _preflight(
    session: Any,
    gh: OperatorGitHub,
    repo: str,
    table_name: str | None,
    result: CloudCheckResult,
) -> dict[str, Any]:
    checks = result.preflight
    ctx: dict[str, Any] = {}
    account = session.client("sts").get_caller_identity()["Account"]
    region = session.region_name
    machine = f"arn:aws:states:{region}:{account}:stateMachine:{MACHINE_NAME}"
    ctx["machine"] = machine
    sfn = session.client("stepfunctions")
    try:
        sfn.describe_state_machine(stateMachineArn=machine)
        running = sfn.list_executions(
            stateMachineArn=machine, statusFilter="RUNNING"
        )["executions"]
        checks.append(
            (
                "state machine",
                not running,
                f"{MACHINE_NAME}, idle"
                if not running
                else f"{len(running)} execution(s) running: wait or "
                "`changeworks status`",
            )
        )
    except Exception as exc:  # noqa: BLE001 - any failure fails the check
        checks.append(
            ("state machine", False, f"{MACHINE_NAME} not found: {exc}")
        )
        return ctx
    pause = _param(session.client("ssm"), PAUSE_PARAM)
    checks.append(
        (
            "kill switch",
            pause == "false",
            "off"
            if pause == "false"
            else f"{PAUSE_PARAM} is {pause!r}: `changeworks resume`",
        )
    )
    try:
        login = gh.login()
    except Exception as exc:  # noqa: BLE001
        checks.append(("approvers", False, f"no gh login: {exc}"))
    else:
        raw = _param(session.client("ssm"), APPROVERS_PARAM)
        checks.append(("approvers", *approver_check(raw, login)))
    name = table_name or _table_output(session.client("cloudformation"))
    if not name:
        checks.append(
            ("table", False, f"no {TABLE_OUTPUT} output on stack {STACK}")
        )
        return ctx
    table = DynamoTable(name, session.client("dynamodb"))
    ctx["table"] = table
    try:
        repo_id = gh.repo_id(repo)
    except Exception as exc:  # noqa: BLE001
        checks.append(("demo repo", False, f"{repo}: {exc}"))
        return ctx
    ctx["repo_id"] = repo_id
    checks.append(("demo repo", True, f"{repo} (id {repo_id})"))
    try:
        ready = table.get(f"READY#{repo_id}", "LATEST") or {}
        holdouts = table.get(f"HOLDOUT#{repo_id}", "SET#LATEST")
        autonomy = table.get(f"REPO#{repo_id}", "AUTONOMY") or {}
    except Exception as exc:  # noqa: BLE001
        checks.append(("table", False, f"{name}: {exc}"))
        return ctx
    level = ready.get("level")
    checks.append(
        (
            "readiness",
            level is not None and int(level) >= MIN_READINESS,
            f"L{level}"
            if level is not None
            else "no READY#/LATEST: run scripts/seed_readiness.py",
        )
    )
    checks.append(
        (
            "holdouts",
            holdouts is not None,
            "SET#LATEST present"
            if holdouts
            else "no HOLDOUT#/SET#LATEST: run scripts/seed_holdouts.py",
        )
    )
    earned = list(autonomy.get("auto_merge") or [])
    checks.append(
        (
            "supervised",
            not earned,
            "auto_merge []"
            if not earned
            else f"auto_merge {earned}: cloud-check never runs where the "
            "factory could merge alone",
        )
    )
    return ctx


def _table_output(cfn: Any) -> str | None:
    try:
        stacks = cfn.describe_stacks(StackName=STACK)["Stacks"]
    except Exception:  # noqa: BLE001 - absent stack: no output
        return None
    for output in (stacks[0].get("Outputs") or []) if stacks else []:
        if output.get("OutputKey") == TABLE_OUTPUT:
            return str(output["OutputValue"])
    return None


def _param(ssm: Any, name: str) -> str | None:
    try:
        return str(ssm.get_parameter(Name=name)["Parameter"]["Value"])
    except ssm.exceptions.ParameterNotFound:
        return None


def _put(ssm: Any, name: str, value: str) -> None:
    ssm.put_parameter(Name=name, Value=value, Type="String", Overwrite=True)


def _find_execution(
    sfn: Any,
    machine: str,
    prefix: str,
    deadline: float,
    clock: Callable[[], float],
    sleep: Callable[[float], Any],
    poll_s: float,
) -> str:
    while True:
        pages = sfn.get_paginator("list_executions").paginate(
            stateMachineArn=machine
        )
        for page in pages:
            for execution in page["executions"]:
                if execution["name"].startswith(prefix):
                    return str(execution["executionArn"])
        if clock() >= deadline:
            raise CheckFailed(
                f"no execution {prefix}<n> started: did the webhook reach "
                "ingress? (App webhook URL and secret, ingress logs)"
            )
        sleep(poll_s)


def _history(sfn: Any, arn: str) -> list[dict[str, Any]]:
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
            return events


def _follow(
    sfn: Any,
    gh: OperatorGitHub,
    table: DynamoTable,
    repo: str,
    run: _Run,
    repo_id: int,
    result: CloudCheckResult,
    *,
    start: float,
    deadline: float,
    clock: Callable[[], float],
    sleep: Callable[[float], Any],
    poll_s: float,
    out: Callable[[str], Any],
) -> str:
    """Print states as they are entered, answer the gates; final status."""
    assert run.execution_arn and run.issue
    printed = 0
    answered: set[str] = set()
    while True:
        status = sfn.describe_execution(executionArn=run.execution_arn)[
            "status"
        ]
        stages = stages_from_history(_history(sfn, run.execution_arn), start)
        result.stages = stages
        for stage in stages[printed:]:
            out(f"{stage.at:6.0f}s  {stage.name}")
        printed = len(stages)
        if status != "RUNNING":
            return str(status)
        current = stages[-1].name if stages else ""
        if current == "WaitInfo":
            raise CheckFailed(
                "triage asked for more information on a complete fixture"
            )
        if current == "Gate1" and "Gate1" not in answered:
            spec = table.get(f"ITEM#{repo_id}#{run.issue}", "SPEC") or {}
            if spec.get("execution") == result.execution and spec.get("spec8"):
                gh.comment(
                    repo, run.issue, f"/changeworks approve {spec['spec8']}"
                )
                answered.add("Gate1")
                out(f"Gate 1: approved spec {spec['spec8']}")
        if current == "Gate2" and "Gate2" not in answered:
            gh.comment(repo, run.issue, "/changeworks refuse")
            answered.add("Gate2")
            out("Gate 2: refused (cloud-check never merges)")
        if clock() >= deadline:
            raise CheckFailed(f"timed out in state {current or 'start'}")
        sleep(poll_s)


def _judge(table: DynamoTable, result: CloudCheckResult) -> None:
    if result.status != "SUCCEEDED":
        result.problems.append(f"execution ended {result.status}")
    missing = missing_stages([s.name for s in result.stages])
    if missing:
        result.problems.append("never entered: " + ", ".join(missing))
    record = table.get(f"RUN#{result.execution}", "RECORD") or {}
    result.problems += record_problems(record)


def _cleanup(
    sfn: Any,
    ssm: Any,
    gh: OperatorGitHub,
    repo: str,
    run: _Run,
    result: CloudCheckResult,
) -> None:
    """Undo every write, each step independent of the others."""
    steps: list[tuple[str, Callable[[], Any]]] = []
    if run.execution_arn:
        steps.append(("execution", lambda: _stop(sfn, run.execution_arn)))
    if run.branch:
        steps.append(("pull request", lambda: _close_pr(gh, repo, run.branch)))
    if run.issue:
        steps.append(
            ("issue", lambda: gh.close_issue(repo, run.issue) or "closed")
        )
    if run.models_before is not None:
        steps.append(
            (
                "models",
                lambda: (
                    _put(ssm, MODELS_PARAM, run.models_before) or "restored"
                ),
            )
        )
    if run.engine_set:
        steps.append(
            ("engine variable", lambda: _restore_engine(gh, repo, run))
        )
    for name, step in steps:
        try:
            result.cleanup.append(f"{name} {step()}")
        except Exception as exc:  # noqa: BLE001 - later steps still run
            result.cleanup.append(f"{name} FAILED ({type(exc).__name__})")
            result.problems.append(f"cleanup of {name} failed: undo by hand")


def _stop(sfn: Any, arn: str | None) -> str:
    status = sfn.describe_execution(executionArn=arn)["status"]
    if status != "RUNNING":
        return status.lower()
    sfn.stop_execution(
        executionArn=arn, error="cloud-check", cause="cloud-check stopped it"
    )
    return "stopped"


def _close_pr(gh: OperatorGitHub, repo: str, branch: str | None) -> str:
    assert branch
    number = gh.open_pull(repo, branch)
    if number is not None:
        gh.close_pull(repo, number)
    gh.delete_branch(repo, branch)
    return "closed, branch deleted" if number else "none, branch deleted"


def _restore_engine(gh: OperatorGitHub, repo: str, run: _Run) -> str:
    if run.engine_before is None:
        gh.delete_variable(repo, ENGINE_VAR)
        return "deleted"
    gh.set_variable(repo, ENGINE_VAR, run.engine_before)
    return "restored"
