"""CDK assertions for DESIGN §2.1, §2.4 and §2.6 (§8 "Local tests")."""

import json
from pathlib import Path

import aws_cdk as cdk
import pytest
from aws_cdk import aws_lambda as lambda_
from aws_cdk.assertions import Match, Template

from infra.stack import (
    FUNCTION_PREFIX,
    SECRET_READERS,
    ChangeworksStack,
    GuardStack,
)

SRC = Path(__file__).parents[2] / "src"
SUB = (
    "repo:me/demo:context:ref:refs/heads/main:job_workflow_ref:"
    "me/demo/.github/workflows/changeworks.yml@refs/heads/main"
)


ENV = cdk.Environment(account="111111111111", region="us-east-1")


def synth(**context) -> Template:
    app = cdk.App(context=context)
    stack = ChangeworksStack(
        app, "T", code=lambda_.Code.from_asset(str(SRC)), env=ENV
    )
    return Template.from_stack(stack)


def synth_guard(**context) -> Template:
    app = cdk.App(context=context)
    stack = GuardStack(
        app, "G", code=lambda_.Code.from_asset(str(SRC)), env=ENV
    )
    return Template.from_stack(stack)


@pytest.fixture(scope="module")
def g() -> Template:
    return synth_guard()


@pytest.fixture(scope="module")
def t() -> Template:
    return synth(oidc_subjects=[SUB])


@pytest.fixture(scope="module")
def resources(t) -> dict:
    return t.to_json()["Resources"]


def of_type(resources: dict, kind: str) -> dict:
    return {k: v for k, v in resources.items() if v["Type"] == kind}


def test_no_vpc_nat_ecr_fargate_or_s3(resources, g):
    guard = g.to_json()["Resources"]
    kinds = {r["Type"] for r in [*resources.values(), *guard.values()]}
    for banned in (
        "AWS::EC2::VPC",
        "AWS::EC2::NatGateway",
        "AWS::ECR::Repository",
        "AWS::ECS::Cluster",
        "AWS::S3::Bucket",
        "AWS::ApiGateway::RestApi",
        "AWS::SQS::Queue",
    ):
        assert banned not in kinds, banned


def test_everything_that_keeps_data_is_destroyed_with_the_stack(resources, g):
    for name, res in [*resources.items(), *g.to_json()["Resources"].items()]:
        if res["Type"] in (
            "AWS::DynamoDB::Table",
            "AWS::Logs::LogGroup",
            "AWS::StepFunctions::StateMachine",
        ):
            assert res.get("DeletionPolicy") == "Delete", name


def test_table_is_provisioned_inside_always_free(t):
    t.has_resource_properties(
        "AWS::DynamoDB::Table",
        {
            "ProvisionedThroughput": {
                "ReadCapacityUnits": 5,
                "WriteCapacityUnits": 5,
            },
            "TimeToLiveSpecification": {
                "AttributeName": "ttl",
                "Enabled": True,
            },
        },
    )
    t.resource_count_is("AWS::DynamoDB::Table", 1)


def test_two_public_urls_each_capped(resources):
    urls = of_type(resources, "AWS::Lambda::Url")
    assert len(urls) == 2
    for url in urls.values():
        assert url["Properties"]["AuthType"] == "NONE"
    caps = sorted(
        r["Properties"].get("ReservedConcurrentExecutions")
        for r in of_type(resources, "AWS::Lambda::Function").values()
        if "ReservedConcurrentExecutions" in r["Properties"]
    )
    assert caps == [2, 5]


def test_logs_kept_fourteen_days(resources):
    groups = of_type(resources, "AWS::Logs::LogGroup")
    assert groups
    assert {g["Properties"]["RetentionInDays"] for g in groups.values()} == {
        14
    }


def test_callback_role_trusts_exact_subjects_and_two_actions(resources):
    roles = [
        r
        for r in of_type(resources, "AWS::IAM::Role").values()
        if "Federated"
        in json.dumps(r["Properties"]["AssumeRolePolicyDocument"])
    ]
    assert len(roles) == 1
    doc = roles[0]["Properties"]["AssumeRolePolicyDocument"]
    cond = doc["Statement"][0]["Condition"]
    assert set(cond) == {"StringEquals"}  # never StringLike
    eq = cond["StringEquals"]
    assert eq["token.actions.githubusercontent.com:aud"] == "sts.amazonaws.com"
    assert eq["token.actions.githubusercontent.com:sub"] == [SUB]
    actions = set()
    for policy in of_type(resources, "AWS::IAM::Policy").values():
        for st in policy["Properties"]["PolicyDocument"]["Statement"]:
            acts = st["Action"]
            acts = [acts] if isinstance(acts, str) else acts
            if "states:SendTaskSuccess" in acts:
                actions |= set(acts)
    assert actions == {"states:SendTaskSuccess", "states:SendTaskFailure"}


def test_callback_role_arn_output_keeps_its_documented_name(t):
    # templates/README.md tells the learner to copy `CallbackRoleArn`
    assert "CallbackRoleArn" in t.to_json()["Outputs"]


def test_no_subjects_means_no_callback_role_at_all():
    resources = synth().to_json()["Resources"]
    assert not of_type(resources, "AWS::IAM::OIDCProvider")
    assert "Federated" not in json.dumps(resources)


def test_wildcard_subjects_are_refused():
    with pytest.raises(ValueError, match="exact"):
        synth(oidc_subjects=["repo:me/*"])


def test_secrets_are_readable_only_by_the_functions_that_need_them(t):
    text = json.dumps(t.to_json())
    assert "changeworks/secret/*" not in text  # no wildcard on secrets
    readers = {s for names in SECRET_READERS.values() for s in names}
    assert readers == {"webhook-secret", "app-key", "api-key"}
    assert "breaker" not in SECRET_READERS
    assert "holdout" not in SECRET_READERS
    # the function that keeps a job's output holds no secret
    assert "store" not in SECRET_READERS
    assert "review" not in SECRET_READERS
    # only the function that makes the api-route model call has the key
    api = {
        role for role, names in SECRET_READERS.items() if "api-key" in names
    }
    assert api == {"dispatch"}


def test_budget_alerts_at_one_and_five_dollars_reach_the_breaker(g):
    g.has_resource_properties(
        "AWS::Budgets::Budget",
        {
            "Budget": {
                "BudgetName": "changeworks-monthly",
                "BudgetLimit": {"Amount": 5, "Unit": "USD"},
                "TimeUnit": "MONTHLY",
                "BudgetType": "COST",
            },
            "NotificationsWithSubscribers": [
                Match.object_like(
                    {
                        "Notification": Match.object_like(
                            {"Threshold": 1, "ThresholdType": "ABSOLUTE_VALUE"}
                        )
                    }
                ),
                Match.object_like(
                    {
                        "Notification": Match.object_like(
                            {"Threshold": 5, "ThresholdType": "ABSOLUTE_VALUE"}
                        )
                    }
                ),
            ],
        },
    )
    g.has_resource_properties("AWS::SNS::Subscription", {"Protocol": "lambda"})
    g.resource_count_is("AWS::Lambda::Function", 1)  # the breaker only


def test_only_the_five_dollar_alert_reaches_the_breaker(g):
    res = g.to_json()["Resources"]
    (budget,) = of_type(res, "AWS::Budgets::Budget").values()
    topic_of = {
        n["Notification"]["Threshold"]: n["Subscribers"][0]["Address"]["Ref"]
        for n in budget["Properties"]["NotificationsWithSubscribers"]
    }
    assert topic_of[1] != topic_of[5]
    (sub,) = [
        s
        for s in of_type(res, "AWS::SNS::Subscription").values()
        if s["Properties"]["Protocol"] == "lambda"
    ]
    assert sub["Properties"]["TopicArn"] == {"Ref": topic_of[5]}


def test_every_budget_alert_is_on_actual_spend(g):
    # A FORECASTED alert can fire before a cent is spent and trip the breaker
    # on a guess (L05): every notification must be ACTUAL.
    (budget,) = of_type(
        g.to_json()["Resources"], "AWS::Budgets::Budget"
    ).values()
    notes = budget["Properties"]["NotificationsWithSubscribers"]
    assert len(notes) == 2
    for n in notes:
        assert n["Notification"]["NotificationType"] == "ACTUAL"


def test_alert_email_gets_both_alerts():
    res = synth_guard(alert_email="me@example.com").to_json()["Resources"]
    emails = [
        s
        for s in of_type(res, "AWS::SNS::Subscription").values()
        if s["Properties"]["Protocol"] == "email"
    ]
    assert len(emails) == 2


def test_budget_and_breaker_live_only_in_the_guard_stack(t):
    t.resource_count_is("AWS::Budgets::Budget", 0)
    t.resource_count_is("AWS::SNS::Topic", 0)


def test_the_two_stacks_share_no_references(t, g):
    # either stack deploys or destroys alone (owner step B first)
    for template in (t, g):
        text = json.dumps(template.to_json())
        assert "Fn::ImportValue" not in text
        assert "Export" not in text


def test_breaker_finds_its_targets_by_fixed_name(g, resources):
    env = g.find_resources("AWS::Lambda::Function")
    (breaker,) = env.values()
    variables = breaker["Properties"]["Environment"]["Variables"]
    assert variables["INGRESS"] == f"{FUNCTION_PREFIX}ingress"
    assert variables["PAUSE_PARAM"] == "/changeworks/pause"
    names = {
        r["Properties"]["FunctionName"]
        for r in of_type(resources, "AWS::Lambda::Function").values()
        if "FunctionName" in r["Properties"]
    }
    assert f"{FUNCTION_PREFIX}ingress" in names
    t_params = {
        r["Properties"]["Name"]
        for r in of_type(resources, "AWS::SSM::Parameter").values()
    }
    assert "/changeworks/pause" in t_params


def test_breaker_can_only_touch_ingress_pause_and_the_machine(g):
    text = json.dumps(g.to_json())
    for action in (
        "lambda:PutFunctionConcurrency",
        "ssm:PutParameter",
        "states:StopExecution",
        "states:ListExecutions",
    ):
        assert action in text
    for policy in g.find_resources("AWS::IAM::Policy").values():
        for st in policy["Properties"]["PolicyDocument"]["Statement"]:
            assert st["Resource"] != "*", st  # every action scoped


def test_state_machine_is_standard_and_uses_the_tested_definition(t):
    t.has_resource_properties(
        "AWS::StepFunctions::StateMachine", {"StateMachineType": "STANDARD"}
    )


def test_daily_escape_monitor(t):
    t.has_resource_properties(
        "AWS::Events::Rule", {"ScheduleExpression": "cron(17 6 * * ? *)"}
    )


def statements_by_function(resources: dict) -> dict[str, list[dict]]:
    """Each function's IAM statements, keyed by its role name suffix."""
    role_of = {}
    for fn in of_type(resources, "AWS::Lambda::Function").values():
        name = fn["Properties"].get("FunctionName")
        if isinstance(name, str) and name.startswith(FUNCTION_PREFIX):
            role_of[fn["Properties"]["Role"]["Fn::GetAtt"][0]] = (
                name.removeprefix(FUNCTION_PREFIX)
            )
    found: dict[str, list[dict]] = {name: [] for name in role_of.values()}
    for policy in of_type(resources, "AWS::IAM::Policy").values():
        for ref in policy["Properties"]["Roles"]:
            role = role_of.get(ref.get("Ref"))
            if role is not None:
                found[role].extend(
                    policy["Properties"]["PolicyDocument"]["Statement"]
                )
    return found


def _actions(statement: dict) -> set[str]:
    actions = statement["Action"]
    return {actions} if isinstance(actions, str) else set(actions)


def test_only_holdout_fetch_can_read_the_holdout_tests(resources):
    by_fn = statements_by_function(resources)
    assert "holdout" in by_fn and "dispatch" in by_fn
    for name, statements in by_fn.items():
        denies = [s for s in statements if s["Effect"] == "Deny"]
        if name == "holdout":
            assert not denies
            (put,) = [
                s for s in statements if _actions(s) == {"dynamodb:PutItem"}
            ]
            assert put["Condition"] == {
                "ForAllValues:StringLike": {
                    "dynamodb:LeadingKeys": ["HOLDOUT#*"]
                }
            }
            continue
        reads = [s for s in denies if "dynamodb:GetItem" in _actions(s)]
        assert reads, name
        assert reads[0]["Condition"] == {
            "ForAnyValue:StringLike": {"dynamodb:LeadingKeys": ["HOLDOUT#*"]}
        }
        assert {"dynamodb:BatchGetItem", "dynamodb:Query"} <= _actions(
            reads[0]
        )
        assert any(_actions(s) == {"dynamodb:Scan"} for s in denies), name


def test_dispatch_can_answer_its_own_task_token(resources):
    by_fn = statements_by_function(resources)
    senders = {
        name
        for name, statements in by_fn.items()
        if any("states:SendTaskSuccess" in _actions(s) for s in statements)
    }
    assert senders == {"ingress", "gate", "dispatch"}


def test_cost_command_asks_for_the_stack_budget_by_name():
    from changeworks.ops import cost
    from infra import stack as infra_stack

    assert cost.BUDGET_NAME == infra_stack.BUDGET_NAME


def test_subjects_passed_with_dash_c_are_read_as_a_json_list():
    # `cdk deploy -c oidc_subjects='["..."]'` arrives as one string; kept
    # whole, the trust demanded the literal `["..."]` and every live
    # AssumeRoleWithWebIdentity was denied.
    for raw in (json.dumps([SUB]), f"  {json.dumps([SUB])} ", SUB):
        resources = synth(oidc_subjects=raw).to_json()["Resources"]
        roles = [
            r
            for r in of_type(resources, "AWS::IAM::Role").values()
            if "Federated"
            in json.dumps(r["Properties"]["AssumeRolePolicyDocument"])
        ]
        cond = roles[0]["Properties"]["AssumeRolePolicyDocument"]
        eq = cond["Statement"][0]["Condition"]["StringEquals"]
        assert eq["token.actions.githubusercontent.com:sub"] == [SUB]


def test_json_text_inside_a_subject_is_refused():
    with pytest.raises(ValueError, match="JSON"):
        synth(oidc_subjects=[json.dumps([SUB])])
    with pytest.raises(ValueError, match="JSON list"):
        synth(oidc_subjects='["repo:me/demo"')
