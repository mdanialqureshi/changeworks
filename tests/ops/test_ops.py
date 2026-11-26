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
    "aws": (0, "aws-cli/2.32.4 Python/3.13 Darwin/25"),
    "docker": (0, "29.0.1\n"),  # `docker version --format` prints the engine
}

#: what `docker version` prints when the client is installed and the
#: engine is not running (Colima stopped, Docker Desktop closed)
NO_ENGINE = (
    1,
    (
        "Cannot connect to the Docker daemon at unix:///var/run/docker.sock. "
        "Is the docker daemon running?"
    ),
)


def tool_checks(versions: dict[str, tuple[int, str]]) -> dict[str, doc.Check]:
    return {c.name: c for c in doc.check_tools(runner(versions))}


def test_tools_need_aws_cli_2_32_or_later():
    checks = tool_checks(ALL_TOOLS)
    assert all(c.ok for c in checks.values())
    old = ALL_TOOLS | {"aws": (0, "aws-cli/2.31.9 Python/3.13")}
    assert not tool_checks(old)["tool aws"].ok


def test_docker_passes_only_when_the_engine_answers():
    calls: list[list[str]] = []

    def run(argv):
        calls.append(list(argv))
        return runner(ALL_TOOLS)(argv)

    checks = {c.name: c for c in doc.check_tools(run)}
    assert ["docker", "version", "--format", "{{.Server.Version}}"] in calls
    assert checks["tool docker"].detail == "engine 29.0.1 running"
    stopped = tool_checks(ALL_TOOLS | {"docker": NO_ENGINE})["tool docker"]
    assert not stopped.ok
    assert stopped.detail == doc.DOCKER_STOPPED
    assert "`colima start`" in stopped.detail
    assert "Docker Desktop" in stopped.detail
    assert "/var/run" not in stopped.detail  # no machine paths in the row
    blank = tool_checks(ALL_TOOLS | {"docker": (0, "\n")})["tool docker"]
    assert not blank.ok  # no server version means no engine
    missing = {k: v for k, v in ALL_TOOLS.items() if k != "docker"}
    gone = tool_checks(missing)["tool docker"]
    assert not gone.ok and gone.detail == doc.DOCKER_MISSING
    assert "brew install colima docker" in gone.detail


USER = f"arn:aws:iam::{ACCOUNT}:user/dev"
ROOT = f"arn:aws:iam::{ACCOUNT}:root"


def iam_world(
    arn: str,
    keys: int,
    region: str = "us-east-1",
    *,
    mfa: int = 1,
    root_mfa: int = 1,
) -> FakeSession:
    return FakeSession(
        {
            "sts": FakeClient(
                {"get_caller_identity": {"Arn": arn, "Account": ACCOUNT}}
            ),
            "iam": FakeClient(
                {
                    "list_access_keys": {"AccessKeyMetadata": [{}] * keys},
                    "list_mfa_devices": {"MFADevices": [{}] * mfa},
                    "get_account_summary": {
                        "SummaryMap": {"AccountMFAEnabled": root_mfa}
                    },
                }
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
    root = doc.check_no_long_lived_keys(iam_world(ROOT, 0), {})
    assert not root[1].ok and "root" in root[1].detail
    west = doc.check_no_long_lived_keys(iam_world(user, 0, "us-west-2"), {})
    assert not west[1].ok


def test_a_root_session_is_refused_with_the_named_profile_fix():
    (_, session) = doc.check_no_long_lived_keys(iam_world(ROOT, 0), {})
    assert not session.ok
    assert (
        session.detail
        == f"root in us-east-1 (root is refused: {doc.ROOT_FIX})"
    )
    for words in (
        "`aws login --profile changeworks`",
        "IAM user",
        "`export AWS_PROFILE=changeworks`",
    ):
        assert words in doc.ROOT_FIX


# --- doctor: MFA (R3) -------------------------------------------------------


def mfa_checks(session: FakeSession) -> dict[str, doc.Check]:
    return {c.name: c for c in doc.check_mfa(session)}


def test_mfa_on_the_iam_user_and_on_root_passes():
    session = iam_world(USER, 0)
    checks = mfa_checks(session)
    assert set(checks) == {"IAM user MFA", "root MFA"}
    assert all(c.ok for c in checks.values())
    assert checks["IAM user MFA"].detail == "dev: 1 device"
    assert checks["root MFA"].detail == "on"
    calls = dict(session.clients["iam"].calls)
    assert calls["list_mfa_devices"] == {"UserName": "dev"}  # the caller's own


def test_an_iam_user_without_mfa_fails_with_the_console_path():
    check = mfa_checks(iam_world(USER, 0, mfa=0))["IAM user MFA"]
    assert not check.ok
    assert check.detail == (
        "dev has none: IAM console → Users → dev → Security credentials → "
        "Multi-factor authentication (MFA) → Assign MFA device"
    )


def test_root_without_mfa_fails_with_the_console_path():
    check = mfa_checks(iam_world(USER, 0, root_mfa=0))["root MFA"]
    assert not check.ok
    assert check.detail == (
        "off: sign in to the console as root, then your account name (top "
        "right) → Security credentials → Multi-factor authentication (MFA) "
        "→ Assign MFA device"
    )


def test_mfa_that_cannot_be_read_fails():
    def refused(**_: Any) -> Any:
        raise ClientError("AccessDenied")

    session = FakeSession(
        {
            "sts": FakeClient({"get_caller_identity": {"Arn": USER}}),
            "iam": FakeClient(
                {"list_mfa_devices": refused, "get_account_summary": refused}
            ),
        }
    )
    checks = mfa_checks(session)
    assert not checks["IAM user MFA"].ok
    assert "iam:ListMFADevices" in checks["IAM user MFA"].detail
    assert not checks["root MFA"].ok
    assert "iam:GetAccountSummary" in checks["root MFA"].detail
    signed_out = FakeSession(
        {
            "sts": FakeClient({}),
            "iam": FakeClient({"get_account_summary": refused}),
        }
    )
    assert not any(c.ok for c in doc.check_mfa(signed_out))


# --- doctor: the profile (R5) -----------------------------------------------


def test_the_profile_checked_is_printed():
    check = doc.check_profile(
        iam_world(USER, 0), {"AWS_PROFILE": "changeworks"}
    )
    assert check.ok and check.detail == "changeworks (from AWS_PROFILE)"
    unset = doc.check_profile(iam_world(USER, 0), {})
    assert unset.ok
    assert unset.detail == (
        "default (AWS_PROFILE is unset); `export AWS_PROFILE=changeworks` "
        "so a stray root session in `default` is never used"
    )


def test_an_unset_profile_that_resolves_to_root_fails():
    check = doc.check_profile(iam_world(ROOT, 0), {})
    assert not check.ok
    assert check.detail == (
        f"default (AWS_PROFILE is unset) is the root user: {doc.ROOT_FIX}"
    )


def test_boto3s_own_profile_order_is_reported():
    # botocore reads AWS_DEFAULT_PROFILE before AWS_PROFILE
    env = {"AWS_DEFAULT_PROFILE": "other", "AWS_PROFILE": "changeworks"}
    check = doc.check_profile(iam_world(USER, 0), env)
    assert check.detail == "other (from AWS_DEFAULT_PROFILE)"


def test_a_profile_that_is_not_signed_in_fails():
    check = doc.check_profile(FakeSession({"sts": FakeClient({})}), {})
    assert not check.ok
    assert check.detail.startswith(
        "default (AWS_PROFILE is unset): not signed in"
    )
    assert "`aws login --profile changeworks`" in check.detail


def test_a_profile_that_does_not_exist_fails_without_a_traceback():
    from botocore.exceptions import ProfileNotFound

    missing = doc.MissingProfile(ProfileNotFound(profile="changewroks"))
    env = {"AWS_PROFILE": "changewroks"}
    check = doc.check_profile(missing, env)
    assert not check.ok
    assert check.detail == (
        "changewroks (from AWS_PROFILE): no such profile in your AWS "
        f"config: {doc.ROOT_FIX}"
    )
    rows = {c.name: c for c in doc.check_no_long_lived_keys(missing, env)}
    assert not rows["aws session"].ok
    assert "changewroks" in rows["aws session"].detail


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


REPO = Path(__file__).parents[2]


def test_the_shipped_guardrails_file_is_unsigned():
    template = REPO / doc.GUARDRAILS
    boxes = sum(
        1
        for line in template.read_text(encoding="utf-8").splitlines()
        if line.startswith("- [")
    )
    check = doc.check_guardrails(template)
    assert not check.ok and "Usage credits are off." in check.detail
    assert check.detail.startswith(f"{boxes} unsigned"), (
        f"{doc.GUARDRAILS} is the template and stays unsigned: put it back "
        f"with `git checkout {doc.GUARDRAILS}` and sign your copy, "
        f"{doc.GUARDRAILS_LOCAL}, instead"
    )


def test_the_signed_copy_is_gitignored():
    ignored = (REPO / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert f"/{doc.GUARDRAILS_LOCAL}" in ignored


def test_doctor_reads_the_local_copy_and_names_the_copy_command(tmp_path):
    notes = tmp_path / "notes"
    notes.mkdir()
    template = (REPO / doc.GUARDRAILS).read_text(encoding="utf-8")
    (notes / "guardrails.md").write_text(template, encoding="utf-8")
    world = green_world()

    def guardrails() -> doc.Check:
        checks = doc.doctor(world, runner(ALL_TOOLS), root=tmp_path, env={})
        return {c.name: c for c in checks}["guardrails signed"]

    missing = guardrails()
    assert not missing.ok
    assert missing.detail == (
        "notes/guardrails.local.md not found: copy the template, then sign "
        "the copy: `cp notes/guardrails.md notes/guardrails.local.md`"
    )
    # a signed template is not read: only the local copy counts
    signed = template.replace(
        "signed: ____ date: ____", "signed: CR date: 2026-11-26"
    )
    signed = signed.replace("- [ ]", "- [x]")
    (notes / "guardrails.md").write_text(signed, encoding="utf-8")
    assert not guardrails().ok
    (notes / "guardrails.md").write_text(template, encoding="utf-8")
    (notes / "guardrails.local.md").write_text(template, encoding="utf-8")
    assert guardrails().detail.startswith(
        f"{template.count('- [ ]')} unsigned"
    )
    (notes / "guardrails.local.md").write_text(signed, encoding="utf-8")
    assert guardrails().ok


def test_guardrails_signed_or_na(tmp_path: Path):
    f = tmp_path / "g.md"
    f.write_text(
        "- [x] **A.** text · signed: CR date: 2026-11-26\n"
        "- [ ] **B.** text · signed: n/a date: n/a\n",
        encoding="utf-8",
    )
    assert doc.check_guardrails(f).ok
    f.write_text(
        "- [x] **A.** text · signed: CR date: ____\n", encoding="utf-8"
    )
    assert not doc.check_guardrails(f).ok
    f.write_text(
        "- [ ] **A.** text · signed: CR date: 2026-11-26\n", encoding="utf-8"
    )
    assert not doc.check_guardrails(f).ok
    assert not doc.check_guardrails(tmp_path / "missing.md").ok


def test_an_api_key_in_the_shell_fails_without_printing_it():
    check = doc.check_no_api_key({"ANTHROPIC_API_KEY": "sk-ant-secret"})
    assert not check.ok and "sk-ant" not in check.detail
    assert doc.check_no_api_key({}).ok


def green_world() -> FakeSession:
    world = iam_world(USER, 0)
    world.clients["budgets"] = budget_world([1.0, 5.0]).clients["budgets"]
    return world


def test_doctor_rows_in_order(tmp_path):
    notes = tmp_path / "notes"
    notes.mkdir()
    (notes / "guardrails.local.md").write_text(
        "- [x] **A.** text · signed: CR date: 2026-11-26\n", encoding="utf-8"
    )
    checks = doc.doctor(
        green_world(),
        runner(ALL_TOOLS),
        root=tmp_path,
        env={"AWS_PROFILE": "changeworks"},
    )
    assert all(c.ok for c in checks), [c for c in checks if not c.ok]
    assert [c.name for c in checks] == [
        *(f"tool {t}" for t in doc.TOOLS),
        "tool aws",
        "aws profile",
        "no access key in env",
        "aws session",
        "IAM user has no access keys",
        "IAM user MFA",
        "root MFA",
        "budget alerts",
        "guardrails signed",
        "no API key in this shell",
    ]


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
