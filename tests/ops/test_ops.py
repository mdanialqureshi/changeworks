"""pause, resume, destroy's audit and doctor (DESIGN §2.6, §2.8)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import boto3
import pytest
from moto import mock_aws

from changeworks.cli import build_parser
from changeworks.ops import destroy as d
from changeworks.ops import doctor as doc
from changeworks.ops import switch

ACCOUNT = "123456789012"


class ClientError(Exception):
    pass


class NotFound(Exception):
    pass


class Pager:
    def __init__(self, pages: list[dict]) -> None:
        self.pages = pages

    def paginate(self, **_: Any) -> list[dict]:
        return self.pages


class FakeClient:
    """Just enough of a boto3 client: methods from a dict."""

    def __init__(
        self,
        methods: dict[str, Any] | None = None,
        pages: dict[str, list[dict]] | None = None,
    ) -> None:
        self.methods = methods or {}
        self.pages = pages or {}
        self.calls: list[tuple[str, dict]] = []
        self.exceptions = SimpleNamespace(
            ClientError=ClientError,
            ParameterNotFound=NotFound,
            ResourceNotFoundException=NotFound,
            StateMachineDoesNotExist=NotFound,
        )

    def __getattr__(self, name: str) -> Any:
        if name not in self.methods:
            raise AttributeError(name)

        def call(**kwargs: Any) -> Any:
            self.calls.append((name, kwargs))
            value = self.methods[name]
            return value(**kwargs) if callable(value) else value

        return call

    def get_paginator(self, name: str) -> Pager:
        return Pager(self.pages.get(name, [{}]))


class FakeSession:
    def __init__(
        self, clients: dict[str, FakeClient], region: str = "us-east-1"
    ) -> None:
        self.clients = clients
        self.region_name = region

    def client(self, name: str) -> FakeClient:
        return self.clients[name]


def gone(**_: Any) -> Any:
    raise ClientError("Stack with id X does not exist")


def empty_world(**overrides: FakeClient) -> FakeSession:
    clients = {
        "cloudformation": FakeClient({"describe_stacks": gone}),
        "resourcegroupstaggingapi": FakeClient(
            pages={"get_resources": [{"ResourceTagMappingList": []}]}
        ),
        "logs": FakeClient(pages={"describe_log_groups": [{"logGroups": []}]}),
        "ssm": FakeClient(
            {"delete_parameters": {}},
            pages={"get_parameters_by_path": [{"Parameters": []}]},
        ),
    }
    clients.update(overrides)
    return FakeSession(clients)


# --- destroy and audit ----------------------------------------------------


def test_an_empty_account_audits_clean():
    result = d.audit(empty_world())
    assert result.clean
    assert result.summary() == "0 billable resources"


def test_every_kind_of_leftover_is_named_and_counted():
    def stacks(StackName: str) -> dict:
        return {"Stacks": [{"StackStatus": "DELETE_FAILED"}]}

    world = empty_world(
        cloudformation=FakeClient({"describe_stacks": stacks}),
        resourcegroupstaggingapi=FakeClient(
            pages={
                "get_resources": [
                    {
                        "ResourceTagMappingList": [
                            {"ResourceARN": "arn:x:table/t"}
                        ]
                    },
                ]
            }
        ),
        logs=FakeClient(
            pages={
                "describe_log_groups": [
                    {
                        "logGroups": [
                            {"logGroupName": d.LOG_PREFIX + "ingress"}
                        ]
                    },
                ]
            }
        ),
    )
    result = d.audit(world)
    assert not result.clean
    text = result.summary()
    assert "stack Changeworks (DELETE_FAILED)" in text
    assert "stack ChangeworksGuard" in text
    assert "CDKToolkit" in text and "--include-bootstrap" in text
    assert "tagged arn:x:table/t" in text
    assert "log group /aws/lambda/changeworks-ingress" in text
    assert text.startswith("5 billable resource(s) left:")


def test_leftover_parameters_are_a_note_not_a_charge():
    world = empty_world(
        ssm=FakeClient(
            pages={
                "get_parameters_by_path": [
                    {"Parameters": [{"Name": "/changeworks/pause"}]}
                ]
            }
        )
    )
    result = d.audit(world)
    assert result.clean
    assert "/changeworks/pause" in result.summary()


def test_destroy_runs_cdk_then_deletes_secrets_in_tens_then_audits():
    names = [f"{d.SECRETS_PATH}s{i}" for i in range(12)]
    ssm = FakeClient(
        {"delete_parameters": {}},
        pages={
            "get_parameters_by_path": [
                {"Parameters": [{"Name": n} for n in names]}
            ]
        },
    )
    ran: list[tuple[str, ...]] = []
    result = d.destroy(
        empty_world(ssm=ssm), lambda argv: ran.append(tuple(argv)) or 0
    )
    assert ran == [d.CDK_DESTROY]
    deleted = [c[1]["Names"] for c in ssm.calls if c[0] == "delete_parameters"]
    assert [len(batch) for batch in deleted] == [10, 2]
    assert result.clean  # the fake still lists them: noted, not billed
    assert "12 SSM parameter(s)" in result.summary()


def test_a_failed_cdk_destroy_is_never_reported_clean():
    ssm = FakeClient(
        {"delete_parameters": {}},
        pages={"get_parameters_by_path": [{"Parameters": []}]},
    )
    result = d.destroy(empty_world(ssm=ssm), lambda argv: 1)
    assert not result.clean
    assert result.billable[0] == "`cdk destroy` exited 1"
    assert not [c for c in ssm.calls if c[0] == "delete_parameters"]


def test_bootstrap_is_removed_only_when_asked_and_bucket_emptied_first():
    state = {"bootstrap": "CREATE_COMPLETE"}

    def stacks(StackName: str) -> dict:
        if StackName == d.BOOTSTRAP and state["bootstrap"]:
            return {"Stacks": [{"StackStatus": state["bootstrap"]}]}
        raise ClientError("does not exist")

    def delete_stack(StackName: str) -> dict:
        state["bootstrap"] = None
        return {}

    waiter = SimpleNamespace(wait=lambda **_: None)
    cfn = FakeClient(
        {
            "describe_stacks": stacks,
            "describe_stack_resources": {
                "StackResources": [
                    {
                        "ResourceType": "AWS::S3::Bucket",
                        "PhysicalResourceId": "cdk-staging",
                    }
                ]
            },
            "delete_stack": delete_stack,
        }
    )
    cfn.get_waiter = lambda name: waiter
    s3 = FakeClient(
        {"delete_objects": {}},
        pages={
            "list_object_versions": [
                {
                    "Versions": [{"Key": "a", "VersionId": "1"}],
                    "DeleteMarkers": [{"Key": "a", "VersionId": "2"}],
                }
            ]
        },
    )
    world = empty_world(cloudformation=cfn, s3=s3)

    kept = d.destroy(world, lambda argv: 0)
    assert "CDKToolkit" in kept.summary() and not s3.calls

    done = d.destroy(world, lambda argv: 0, include_bootstrap=True)
    assert done.clean
    assert s3.calls[0][1]["Delete"]["Objects"] == [
        {"Key": "a", "VersionId": "1"},
        {"Key": "a", "VersionId": "2"},
    ]
    assert ("delete_stack", {"StackName": d.BOOTSTRAP}) in cfn.calls


# --- pause and resume -------------------------------------------------------


@pytest.fixture
def aws():
    with mock_aws():
        yield boto3.Session(region_name="us-east-1")


class Mixed:
    """moto for ssm, sts and stepfunctions; a fake lambda client."""

    def __init__(self, real: Any, lam: FakeClient) -> None:
        self.real, self.lam = real, lam
        self.region_name = real.region_name

    def client(self, name: str) -> Any:
        return self.lam if name == "lambda" else self.real.client(name)


def test_pause_before_the_stack_exists_fails_loudly(aws):
    with pytest.raises(switch.SwitchError, match="make deploy"):
        switch.pause(aws)
    with pytest.raises(aws.client("ssm").exceptions.ParameterNotFound):
        aws.client("ssm").get_parameter(Name=switch.PAUSE_PARAM)


def test_pause_then_resume_flips_the_flag(aws):
    ssm = aws.client("ssm")
    ssm.put_parameter(Name=switch.PAUSE_PARAM, Value="false", Type="String")
    lam = FakeClient(
        {"get_function_concurrency": {"ReservedConcurrentExecutions": 5}}
    )
    session = Mixed(aws, lam)
    assert switch.pause(session) == switch.SwitchResult(True, ())
    value = ssm.get_parameter(Name=switch.PAUSE_PARAM)["Parameter"]["Value"]
    assert value == "true"
    assert switch.resume(session).paused is False
    value = ssm.get_parameter(Name=switch.PAUSE_PARAM)["Parameter"]["Value"]
    assert value == "false"


def test_resume_refuses_after_the_breaker(aws):
    ssm = aws.client("ssm")
    ssm.put_parameter(Name=switch.PAUSE_PARAM, Value="true", Type="String")
    lam = FakeClient(
        {"get_function_concurrency": {"ReservedConcurrentExecutions": 0}}
    )
    with pytest.raises(switch.SwitchError, match="breaker fired"):
        switch.resume(Mixed(aws, lam))
    value = ssm.get_parameter(Name=switch.PAUSE_PARAM)["Parameter"]["Value"]
    assert value == "true"  # still paused


# --- doctor ------------------------------------------------------------------


def runner(versions: dict[str, tuple[int, str]]):
    def run(argv):
        if argv[0] not in versions:
            raise FileNotFoundError(argv[0])
        return versions[argv[0]]

    return run


ALL_TOOLS = {t: (0, f"{t} 1.0") for t in doc.TOOLS} | {
    "aws": (0, "aws-cli/2.32.4 Python/3.13 Darwin/25")
}


def test_tools_need_aws_cli_2_32_or_later():
    checks = {c.name: c for c in doc.check_tools(runner(ALL_TOOLS))}
    assert all(c.ok for c in checks.values())
    old = ALL_TOOLS | {"aws": (0, "aws-cli/2.31.9 Python/3.13")}
    assert not {c.name: c for c in doc.check_tools(runner(old))}["tool aws"].ok
    missing = {k: v for k, v in ALL_TOOLS.items() if k != "docker"}
    checks = {c.name: c for c in doc.check_tools(runner(missing))}
    assert not checks["tool docker"].ok


def iam_world(arn: str, keys: int, region: str = "us-east-1") -> FakeSession:
    return FakeSession(
        {
            "sts": FakeClient(
                {"get_caller_identity": {"Arn": arn, "Account": ACCOUNT}}
            ),
            "iam": FakeClient(
                {"list_access_keys": {"AccessKeyMetadata": [{}] * keys}}
            ),
        },
        region=region,
    )


def test_long_lived_keys_root_and_region_all_fail():
    user = f"arn:aws:iam::{ACCOUNT}:user/dev"
    ok = doc.check_no_long_lived_keys(iam_world(user, 0), {})
    assert all(c.ok for c in ok)
    env_key = doc.check_no_long_lived_keys(
        iam_world(user, 0), {"AWS_ACCESS_KEY_ID": "AKIAEXAMPLE"}
    )
    assert not env_key[0].ok and "AKIA" not in env_key[0].detail
    temp = doc.check_no_long_lived_keys(
        iam_world(user, 0), {"AWS_ACCESS_KEY_ID": "ASIAEXAMPLE"}
    )
    assert temp[0].ok
    assert not doc.check_no_long_lived_keys(iam_world(user, 1), {})[2].ok
    root = doc.check_no_long_lived_keys(
        iam_world(f"arn:aws:iam::{ACCOUNT}:root", 0), {}
    )
    assert not root[1].ok and "root" in root[1].detail
    west = doc.check_no_long_lived_keys(iam_world(user, 0, "us-west-2"), {})
    assert not west[1].ok


def budget_world(thresholds: list[float]) -> FakeSession:
    return FakeSession(
        {
            "sts": FakeClient({"get_caller_identity": {"Account": ACCOUNT}}),
            "budgets": FakeClient(
                {
                    "describe_budgets": {
                        "Budgets": [{"BudgetName": "b", "BudgetType": "COST"}]
                    },
                    "describe_notifications_for_budget": {
                        "Notifications": [
                            {"Threshold": t, "ThresholdType": "ABSOLUTE_VALUE"}
                            for t in thresholds
                        ]
                    },
                }
            ),
        }
    )


def test_budget_needs_both_alerts():
    assert doc.check_budget(budget_world([1.0, 5.0])).ok
    assert not doc.check_budget(budget_world([5.0])).ok
    broken = FakeSession({"sts": FakeClient({})})
    assert not doc.check_budget(broken).ok  # can't read means fail


def test_the_shipped_guardrails_file_is_unsigned():
    root = Path(__file__).parents[2]
    check = doc.check_guardrails(root / "notes" / "guardrails.md")
    assert not check.ok and "Usage credits are off." in check.detail


def test_guardrails_signed_or_na(tmp_path: Path):
    f = tmp_path / "g.md"
    f.write_text(
        "- [x] **A.** text · signed: DQ date: 2026-11-26\n"
        "- [ ] **B.** text · signed: n/a date: n/a\n",
        encoding="utf-8",
    )
    assert doc.check_guardrails(f).ok
    f.write_text(
        "- [x] **A.** text · signed: DQ date: ____\n", encoding="utf-8"
    )
    assert not doc.check_guardrails(f).ok
    f.write_text(
        "- [ ] **A.** text · signed: DQ date: 2026-11-26\n", encoding="utf-8"
    )
    assert not doc.check_guardrails(f).ok
    assert not doc.check_guardrails(tmp_path / "missing.md").ok


def test_an_api_key_in_the_shell_fails_without_printing_it():
    check = doc.check_no_api_key({"ANTHROPIC_API_KEY": "sk-ant-secret"})
    assert not check.ok and "sk-ant" not in check.detail
    assert doc.check_no_api_key({}).ok


def test_report_is_green_only_when_every_check_passes():
    ok, text = doc.report([doc.Check("a", True, "x")])
    assert ok and text.endswith("doctor: green")
    ok, text = doc.report(
        [doc.Check("a", True, "x"), doc.Check("b", False, "y")]
    )
    assert not ok and "FAIL b: y" in text


def test_cli_has_the_operator_commands():
    parser = build_parser()
    for argv in (
        ["doctor"],
        ["pause"],
        ["resume"],
        ["destroy", "--audit-only"],
        ["destroy", "--include-bootstrap"],
    ):
        assert parser.parse_args(argv).func
