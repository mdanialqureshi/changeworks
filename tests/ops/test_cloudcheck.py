"""cloud-check on moto (SSM, DynamoDB, STS, Step Functions) and fakes.

The deployed execution is played by :class:`PlayedSfn`: it walks the
state machine's states one poll at a time, waits at Gate 1 and Gate 2
for the operator's comments, and writes the rows the real Lambdas would
(``SPEC``, ``RECORD``). The operator's GitHub is :class:`FakeOperator`.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import boto3
import pytest
from moto import mock_aws

from changeworks.jobs import scripted
from changeworks.ops import cloudcheck as cc
from changeworks.state.dynamo import DynamoTable

REGION = "us-east-1"
REPO = "acme/demo"
REPO_ID = 501
ISSUE = 41
TABLE = "changeworks-test"
EXECUTION = f"W-{REPO_ID}-{ISSUE}-1"
SPEC8 = "1a2b3c4d"
LOGIN = "Operator-1"


class FakeOperator:
    """The operator's GitHub: records every call."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...]]] = []
        self.variables: dict[str, str] = {}
        self.comments: list[str] = []
        self.labelled = False
        self.closed: set[int] = set()
        self.pull: int | None = 12
        self.fail_on: str | None = None

    def _log(self, name: str, *args: Any) -> None:
        self.calls.append((name, args))
        if name == self.fail_on:
            raise RuntimeError(name)

    def login(self) -> str:
        self._log("login")
        return LOGIN

    def repo_id(self, repo: str) -> int:
        self._log("repo_id", repo)
        return REPO_ID

    def create_issue(self, repo: str, title: str, body: str) -> int:
        self._log("create_issue", repo)
        return ISSUE

    def add_label(self, repo: str, issue: int, label: str) -> None:
        self._log("add_label", issue, label)
        self.labelled = True

    def comment(self, repo: str, issue: int, body: str) -> None:
        self._log("comment", issue, body)
        self.comments.append(body)

    def close_issue(self, repo: str, issue: int) -> None:
        self._log("close_issue", issue)
        self.closed.add(issue)

    def get_variable(self, repo: str, name: str) -> str | None:
        return self.variables.get(name)

    def set_variable(self, repo: str, name: str, value: str) -> None:
        self._log("set_variable", name, value)
        self.variables[name] = value

    def delete_variable(self, repo: str, name: str) -> None:
        self._log("delete_variable", name)
        self.variables.pop(name, None)

    def open_pull(self, repo: str, branch: str) -> int | None:
        self._log("open_pull", branch)
        return self.pull

    def close_pull(self, repo: str, number: int) -> None:
        self._log("close_pull", number)

    def delete_branch(self, repo: str, branch: str) -> None:
        self._log("delete_branch", branch)


class Clock:
    def __init__(self, sfn: PlayedSfn | None = None) -> None:
        self.now = 1_800_000_000.0
        self.sfn = sfn

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds
        if self.sfn is not None:
            self.sfn.tick(self.now)


class PlayedSfn:
    """A deployed execution, one state per poll, gates on comments."""

    def __init__(
        self,
        gh: FakeOperator,
        table: DynamoTable,
        states: tuple[str, ...] = cc.EXPECTED,
        record: dict[str, Any] | None = None,
        running: list[str] | None = None,
    ) -> None:
        self.gh = gh
        self.table = table
        self.states = states
        self.record = record or {
            "stop": "refused_at_gate2",
            "paid_usd": Decimal(0),
            "billing_modes": ["subscription"],
            "engines": ["scripted"],
        }
        self.running = running or []
        self.arn = f"arn:aws:states:{REGION}:123:execution:m:{EXECUTION}"
        self.entered: list[tuple[str, float]] = []
        self.done = False
        self.stopped = False
        self.started = False

    # the simulation -----------------------------------------------------

    def tick(self, now: float) -> None:
        if not self.gh.labelled or self.done or self.stopped:
            return
        if not self.started:
            self.started = True
            self._enter(self.states[0], now)
            return
        current = self.entered[-1][0]
        if current == "Gate1" and f"/changeworks approve {SPEC8}" not in (
            self.gh.comments
        ):
            return
        if (
            current == "Gate2"
            and "/changeworks refuse" not in self.gh.comments
        ):
            return
        index = self.states.index(current)
        if index + 1 == len(self.states):
            self.done = True
            return
        self._enter(self.states[index + 1], now)

    def _enter(self, name: str, now: float) -> None:
        self.entered.append((name, now))
        if name == "Spec":
            self.table.put(
                {
                    "pk": f"ITEM#{REPO_ID}#{ISSUE}",
                    "sk": "SPEC",
                    "execution": EXECUTION,
                    "spec8": SPEC8,
                }
            )
        if name == "Record":
            self.table.put(
                {"pk": f"RUN#{EXECUTION}", "sk": "RECORD", **self.record}
            )

    # the boto3 surface ----------------------------------------------------

    def describe_state_machine(self, stateMachineArn: str) -> dict:
        return {"stateMachineArn": stateMachineArn}

    def list_executions(self, stateMachineArn: str, statusFilter: str):
        return {"executions": [{"name": n} for n in self.running]}

    def get_paginator(self, name: str) -> Any:
        sfn = self

        class Pager:
            def paginate(self, **_: Any) -> list[dict]:
                rows = []
                if sfn.started:
                    rows = [{"name": EXECUTION, "executionArn": sfn.arn}]
                return [{"executions": rows}]

        return Pager()

    def describe_execution(self, executionArn: str) -> dict:
        if self.stopped:
            return {"status": "ABORTED"}
        return {"status": "SUCCEEDED" if self.done else "RUNNING"}

    def get_execution_history(self, **kwargs: Any) -> dict:
        events = [
            {
                "type": "TaskStateEntered",
                "timestamp": datetime.fromtimestamp(at, UTC),
                "stateEnteredEventDetails": {"name": name},
            }
            for name, at in self.entered
        ]
        if "nextToken" in kwargs:
            return {"events": events[2:]}
        if len(events) > 2:
            return {"events": events[:2], "nextToken": "more"}
        return {"events": events}

    def stop_execution(self, **_: Any) -> None:
        self.stopped = True


class Session:
    """A boto3 session whose Step Functions is the played one."""

    def __init__(self, sfn: Any) -> None:
        self.region_name = REGION
        self.sfn = sfn

    def client(self, name: str) -> Any:
        if name == "stepfunctions" and self.sfn is not None:
            return self.sfn
        return boto3.client(name, region_name=REGION)


@pytest.fixture
def aws(monkeypatch: pytest.MonkeyPatch) -> Iterator[DynamoTable]:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    with mock_aws():
        ssm = boto3.client("ssm", region_name=REGION)
        ssm.put_parameter(Name=cc.PAUSE_PARAM, Value="false", Type="String")
        ssm.put_parameter(
            Name=cc.MODELS_PARAM,
            Value='{"default": "claude-haiku-5-5", "route": "api"}',
            Type="String",
        )
        ssm.put_parameter(
            Name=cc.APPROVERS_PARAM, Value=json.dumps([LOGIN]), Type="String"
        )
        ddb = boto3.client("dynamodb", region_name=REGION)
        ddb.create_table(
            TableName=TABLE,
            KeySchema=[
                {"AttributeName": "pk", "KeyType": "HASH"},
                {"AttributeName": "sk", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "pk", "AttributeType": "S"},
                {"AttributeName": "sk", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        table = DynamoTable(TABLE, ddb)
        table.put({"pk": f"READY#{REPO_ID}", "sk": "LATEST", "level": 3})
        table.put({"pk": f"HOLDOUT#{REPO_ID}", "sk": "SET#LATEST"})
        yield table


def models() -> dict[str, Any]:
    ssm = boto3.client("ssm", region_name=REGION)
    value = ssm.get_parameter(Name=cc.MODELS_PARAM)["Parameter"]["Value"]
    return json.loads(value)


def check(sfn: PlayedSfn, gh: FakeOperator, **kw: Any) -> cc.CloudCheckResult:
    clock = Clock(sfn)
    lines: list[str] = []
    result = cc.cloud_check(
        Session(sfn),
        gh,
        repo=REPO,
        table_name=TABLE,
        clock=clock,
        sleep=clock.sleep,
        out=lines.append,
        **kw,
    )
    result.lines = lines  # type: ignore[attr-defined]
    return result


# --- the whole run ---------------------------------------------------------


def test_a_healthy_stack_goes_green_and_everything_is_put_back(aws):
    gh = FakeOperator()
    sfn = PlayedSfn(gh, aws)
    result = check(sfn, gh)
    assert result.ok, result.summary()
    assert [s.name for s in result.stages] == list(cc.EXPECTED)
    assert result.status == "SUCCEEDED"
    assert gh.comments == [
        f"/changeworks approve {SPEC8}",
        "/changeworks refuse",
    ]
    # cleanup: route and engine variable restored, PR, branch and issue
    assert models()["route"] == "api"
    assert cc.ENGINE_VAR not in gh.variables
    assert ("close_pull", (12,)) in gh.calls
    assert ("delete_branch", (f"changeworks/issue-{ISSUE}-1",)) in gh.calls
    assert gh.closed == {ISSUE}
    text = result.summary()
    assert text.endswith("cloud-check: green")
    assert "Gate2" in text and "cleanup: issue closed" in text


def test_route_is_plan_and_engine_scripted_while_it_runs(aws):
    gh = FakeOperator()
    seen: dict[str, Any] = {}

    class Watching(PlayedSfn):
        def _enter(self, name: str, now: float) -> None:
            if name == "Implement":
                seen["route"] = models()["route"]
                seen["engine"] = gh.variables.get(cc.ENGINE_VAR)
            super()._enter(name, now)

    assert check(Watching(gh, aws), gh).ok
    assert seen == {"route": "plan", "engine": "scripted"}


def test_an_existing_engine_variable_is_restored_not_deleted(aws):
    gh = FakeOperator()
    gh.variables[cc.ENGINE_VAR] = "claude-code"
    assert check(PlayedSfn(gh, aws), gh).ok
    assert gh.variables[cc.ENGINE_VAR] == "claude-code"


def test_a_money_or_stop_problem_in_the_record_fails(aws):
    gh = FakeOperator()
    record = {
        "stop": "merged",
        "paid_usd": Decimal("0.04"),
        "billing_modes": ["api"],
    }
    result = check(PlayedSfn(gh, aws, record=record), gh)
    assert not result.ok
    text = result.summary()
    assert "not refused_at_gate2" in text
    assert "paid_usd is 0.04" in text
    assert "not subscription" in text
    assert "not ['scripted']" in text  # no engines recorded at all


def test_a_live_engine_in_the_record_fails_even_at_zero_cost(aws):
    # on the plan route Claude Code is also $0: only the engine shows
    # that the workflow ignored CHANGEWORKS_ENGINE
    gh = FakeOperator()
    record = {
        "stop": "refused_at_gate2",
        "paid_usd": Decimal(0),
        "billing_modes": ["subscription"],
        "engines": ["claude-code"],
    }
    result = check(PlayedSfn(gh, aws, record=record), gh)
    assert not result.ok
    assert "engines ['claude-code'], not ['scripted']" in result.summary()


def test_the_fixture_issue_matches_the_recorded_answers() -> None:
    # the scripted job replays only this issue; its recorded spec names
    # the one file the issue asks for
    draft = json.loads(
        scripted.recorded(scripted.DRAFT).read_text(encoding="utf-8")
    )["structured_output"]
    assert draft["only_touch"] == ["cloud-check.md"]
    assert "cloud-check.md" in cc.FIXTURE_TITLE
    assert "### Files\n\ncloud-check.md\n" in cc.FIXTURE_BODY


def test_a_skipped_stage_is_named(aws):
    gh = FakeOperator()
    states = tuple(s for s in cc.EXPECTED if s != "CiWait")
    result = check(PlayedSfn(gh, aws, states=states), gh)
    assert not result.ok
    assert "never entered: CiWait" in result.summary()


def test_needs_info_fails_and_stops_the_execution(aws):
    gh = FakeOperator()
    sfn = PlayedSfn(gh, aws, states=("Intake", "Triage", "WaitInfo", "End"))
    result = check(sfn, gh)
    assert not result.ok
    assert "asked for more information" in result.summary()
    assert sfn.stopped
    assert gh.comments == []
    assert models()["route"] == "api"


def test_a_stuck_gate_times_out_stops_and_cleans_up(aws):
    gh = FakeOperator()

    class NoSpec(PlayedSfn):
        def _enter(self, name: str, now: float) -> None:
            self.entered.append((name, now))  # never writes SPEC

    sfn = NoSpec(gh, aws)
    result = check(sfn, gh, timeout_s=600, poll_s=15)
    assert not result.ok
    assert "timed out in state Gate1" in result.summary()
    assert sfn.stopped
    assert gh.closed == {ISSUE}
    assert models()["route"] == "api"


def test_no_webhook_means_no_execution_and_a_clear_hint(aws):
    gh = FakeOperator()
    sfn = PlayedSfn(gh, aws)
    sfn.tick = lambda now: None  # type: ignore[method-assign]
    result = check(sfn, gh, timeout_s=60)
    assert not result.ok
    assert "did the webhook reach ingress" in result.summary()
    assert gh.closed == {ISSUE}


def test_cleanup_steps_are_independent(aws):
    gh = FakeOperator()
    gh.fail_on = "close_pull"
    result = check(PlayedSfn(gh, aws), gh)
    assert not result.ok
    assert "pull request FAILED" in result.summary()
    assert gh.closed == {ISSUE}  # later steps still ran
    assert models()["route"] == "api"


# --- preflight -------------------------------------------------------------


def test_preflight_refuses_and_writes_nothing(aws):
    gh = FakeOperator()
    ssm = boto3.client("ssm", region_name=REGION)
    ssm.put_parameter(
        Name=cc.PAUSE_PARAM, Value="true", Type="String", Overwrite=True
    )
    aws.put({"pk": f"READY#{REPO_ID}", "sk": "LATEST", "level": 1})
    aws.put(
        {"pk": f"REPO#{REPO_ID}", "sk": "AUTONOMY", "auto_merge": ["docs"]}
    )
    aws.put({"pk": f"HOLDOUT#{REPO_ID}", "sk": "OTHER"})
    boto3.client("dynamodb", region_name=REGION).delete_item(
        TableName=TABLE,
        Key={"pk": {"S": f"HOLDOUT#{REPO_ID}"}, "sk": {"S": "SET#LATEST"}},
    )
    sfn = PlayedSfn(gh, aws, running=["W-501-9-1"])
    result = check(sfn, gh)
    assert not result.ok
    text = result.summary()
    assert "FAIL preflight state machine: 1 execution(s) running" in text
    assert "FAIL preflight kill switch" in text
    assert "FAIL preflight readiness: L1" in text
    assert "scripts/seed_holdouts.py" in text
    assert "FAIL preflight supervised: auto_merge ['docs']" in text
    assert not any(c[0] in ("create_issue", "set_variable") for c in gh.calls)
    assert models()["route"] == "api"


def _approvers(value: str) -> None:
    boto3.client("ssm", region_name=REGION).put_parameter(
        Name=cc.APPROVERS_PARAM, Value=value, Type="String", Overwrite=True
    )


def _fix(value: str) -> str:
    return (
        "aws ssm put-parameter --name /changeworks/approvers --type String "
        f"--overwrite --value '{value}'"
    )


def test_an_empty_approver_list_stops_before_any_issue(aws):
    # a fresh deploy: ingress would refuse the label and the run would
    # wait out its timeout for an execution that never starts
    _approvers("[]")
    gh = FakeOperator()
    result = check(PlayedSfn(gh, aws), gh)
    assert not result.ok
    text = result.summary()
    assert "FAIL preflight approvers: Operator-1 is not on" in text
    assert _fix(f'["{LOGIN}"]') in text
    assert not any(
        c[0] in ("create_issue", "add_label", "set_variable") for c in gh.calls
    )
    assert models()["route"] == "api"


def test_a_login_missing_from_the_approvers_fails_and_keeps_the_others(aws):
    _approvers('["alice", "bob"]')
    gh = FakeOperator()
    result = check(PlayedSfn(gh, aws), gh)
    assert not result.ok
    text = result.summary()
    assert 'Operator-1 is not on /changeworks/approvers ["alice", "bob"]' in (
        text
    )
    assert _fix(f'["alice", "bob", "{LOGIN}"]') in text
    assert not any(c[0] == "create_issue" for c in gh.calls)


def test_a_login_on_the_approvers_passes(aws):
    _approvers(f'["alice", "{LOGIN}"]')
    result = cc.CloudCheckResult()
    gh = FakeOperator()
    cc._preflight(Session(PlayedSfn(gh, aws)), gh, REPO, TABLE, result)
    assert result.ok, result.summary()
    assert (
        "approvers",
        True,
        "Operator-1 is on /changeworks/approvers",
    ) in result.preflight


def test_approver_logins_compare_case_insensitively(aws):
    _approvers('[" OPERATOR-1 "]')
    result = cc.CloudCheckResult()
    gh = FakeOperator()
    cc._preflight(Session(PlayedSfn(gh, aws)), gh, REPO, TABLE, result)
    assert result.ok, result.summary()
    assert cc.approver_check('["operator-1"]', "Operator-1")[0]
    assert not cc.approver_check('["operator-2"]', "Operator-1")[0]


def test_a_missing_or_malformed_approver_list_names_the_fix():
    for raw in (None, "not json", '{"a": 1}', "[1]"):
        ok, detail = cc.approver_check(raw, "me")
        assert not ok
        assert detail.endswith(_fix('["me"]')), detail


def test_preflight_with_moto_step_functions_finds_no_machine(aws):
    gh = FakeOperator()
    clock = Clock()
    result = cc.cloud_check(
        Session(None),
        gh,
        repo=REPO,
        table_name=TABLE,
        clock=clock,
        sleep=clock.sleep,
        out=lambda line: None,
    )
    assert not result.ok
    assert "changeworks-item not found" in result.summary()


def test_preflight_with_moto_step_functions_sees_the_idle_machine(aws):
    iam = boto3.client("iam", region_name=REGION)
    role = iam.create_role(RoleName="sfn", AssumeRolePolicyDocument="{}")[
        "Role"
    ]["Arn"]
    boto3.client("stepfunctions", region_name=REGION).create_state_machine(
        name=cc.MACHINE_NAME,
        definition=json.dumps(
            {"StartAt": "A", "States": {"A": {"Type": "Succeed"}}}
        ),
        roleArn=role,
    )
    result = cc.CloudCheckResult()
    ctx = cc._preflight(Session(None), FakeOperator(), REPO, TABLE, result)
    assert result.ok, result.summary()
    assert ctx["repo_id"] == REPO_ID
    assert ctx["machine"].endswith(":stateMachine:changeworks-item")


def test_the_table_name_comes_from_the_stack_output():
    class Cfn:
        def describe_stacks(self, StackName: str) -> dict:
            assert StackName == "Changeworks"
            return {
                "Stacks": [
                    {
                        "Outputs": [
                            {"OutputKey": "Other", "OutputValue": "x"},
                            {"OutputKey": "TableName", "OutputValue": "t1"},
                        ]
                    }
                ]
            }

    class Missing:
        def describe_stacks(self, StackName: str) -> dict:
            raise RuntimeError("Stack with id Changeworks does not exist")

    assert cc._table_output(Cfn()) == "t1"
    assert cc._table_output(Missing()) is None


# --- pure helpers ------------------------------------------------------------


def test_with_plan_route_keeps_everything_else():
    out = json.loads(cc.with_plan_route('{"default": "m", "route": "api"}'))
    assert out == {"default": "m", "route": "plan"}
    assert json.loads(cc.with_plan_route("")) == {"route": "plan"}
    with pytest.raises(cc.CheckFailed):
        cc.with_plan_route("[1]")


def test_stages_from_history_times_each_state():
    t0 = 100.0
    events = [
        {"type": "ExecutionStarted", "timestamp": 100.0},
        {
            "type": "PassStateEntered",
            "timestamp": 101.0,
            "stateEnteredEventDetails": {"name": "Start"},
        },
        {
            "type": "TaskStateEntered",
            "timestamp": 104.0,
            "stateEnteredEventDetails": {"name": "Intake"},
        },
    ]
    stages = cc.stages_from_history(events, t0)
    assert stages == [cc.Stage("Start", 1.0, 3.0), cc.Stage("Intake", 4.0)]


def test_missing_stages_keeps_order():
    assert cc.missing_stages(["Intake", "Gate2"])[:3] == [
        "Triage",
        "Reserve",
        "Spec",
    ]
    assert cc.missing_stages(list(cc.EXPECTED)) == []


# --- the gh CLI client -------------------------------------------------------


def test_gh_cli_builds_api_calls_and_maps_404():
    calls: list[list[str]] = []
    replies = {
        ("GET", "user"): (0, '{"login": "Operator-1"}'),
        ("GET", "repos/acme/demo"): (0, '{"id": 501}'),
        ("POST", "repos/acme/demo/issues"): (0, '{"number": 41}'),
        ("GET", "repos/acme/demo/actions/variables/CHANGEWORKS_ENGINE"): (
            1,
            "gh: Not Found (HTTP 404)",
        ),
        ("POST", "repos/acme/demo/actions/variables"): (0, ""),
        ("GET", "repos/acme/demo/pulls?state=open&head=acme:b"): (0, "[]"),
        ("DELETE", "repos/acme/demo/git/refs/heads/b"): (1, "HTTP 404"),
    }

    def run(argv: list[str]) -> tuple[int, str]:
        calls.append(list(argv))
        return replies[(argv[3], argv[4])]

    gh = cc.GhCli(run)
    assert gh.repo_id(REPO) == 501
    assert gh.create_issue(REPO, "t", "b") == 41
    assert calls[1][-4:] == ["-f", "title=t", "-f", "body=b"]
    assert gh.login() == "Operator-1"
    assert gh.get_variable(REPO, cc.ENGINE_VAR) is None
    gh.set_variable(REPO, cc.ENGINE_VAR, "scripted")
    assert calls[-1][3:] == [
        "POST",
        "repos/acme/demo/actions/variables",
        "-f",
        "name=CHANGEWORKS_ENGINE",
        "-f",
        "value=scripted",
    ]
    assert gh.open_pull(REPO, "b") is None
    gh.delete_branch(REPO, "b")  # 404 is fine


def test_gh_cli_errors_name_the_call_only():
    gh = cc.GhCli(lambda argv: (1, "token ghp_secret leaked?"))
    with pytest.raises(cc.GhError) as caught:
        gh.repo_id(REPO)
    assert "ghp_secret" not in str(caught.value)
    assert "repos/acme/demo" in str(caught.value)
