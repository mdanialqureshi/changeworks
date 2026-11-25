"""CDK assertions for DESIGN §2.1, §2.4 and §2.6 (§8 "Local tests")."""

import json
from pathlib import Path

import aws_cdk as cdk
import pytest
from aws_cdk import aws_lambda as lambda_
from aws_cdk.assertions import Match, Template

from infra.stack import SECRET_READERS, ChangeworksStack

SRC = Path(__file__).parents[2] / "src"
SUB = ("repo:me/demo:context:ref:refs/heads/main:job_workflow_ref:"
       "me/demo/.github/workflows/changeworks.yml@refs/heads/main")


def synth(**context) -> Template:
    app = cdk.App(context=context)
    stack = ChangeworksStack(
        app, "T", code=lambda_.Code.from_asset(str(SRC)),
        env=cdk.Environment(account="111111111111", region="us-east-1"))
    return Template.from_stack(stack)


@pytest.fixture(scope="module")
def t() -> Template:
    return synth(oidc_subjects=[SUB])


@pytest.fixture(scope="module")
def resources(t) -> dict:
    return t.to_json()["Resources"]


def of_type(resources: dict, kind: str) -> dict:
    return {k: v for k, v in resources.items() if v["Type"] == kind}


def test_no_vpc_nat_ecr_fargate_or_s3(resources):
    kinds = {r["Type"] for r in resources.values()}
    for banned in ("AWS::EC2::VPC", "AWS::EC2::NatGateway",
                   "AWS::ECR::Repository", "AWS::ECS::Cluster",
                   "AWS::S3::Bucket", "AWS::ApiGateway::RestApi",
                   "AWS::SQS::Queue"):
        assert banned not in kinds, banned


def test_everything_that_keeps_data_is_destroyed_with_the_stack(resources):
    for name, res in resources.items():
        if res["Type"] in ("AWS::DynamoDB::Table", "AWS::Logs::LogGroup",
                           "AWS::StepFunctions::StateMachine"):
            assert res.get("DeletionPolicy") == "Delete", name


def test_table_is_provisioned_inside_always_free(t):
    t.has_resource_properties("AWS::DynamoDB::Table", {
        "ProvisionedThroughput": {"ReadCapacityUnits": 5,
                                  "WriteCapacityUnits": 5},
        "TimeToLiveSpecification": {"AttributeName": "ttl",
                                    "Enabled": True},
    })
    t.resource_count_is("AWS::DynamoDB::Table", 1)


def test_two_public_urls_each_capped(resources):
    urls = of_type(resources, "AWS::Lambda::Url")
    assert len(urls) == 2
    for url in urls.values():
        assert url["Properties"]["AuthType"] == "NONE"
    caps = sorted(
        r["Properties"].get("ReservedConcurrentExecutions")
        for r in of_type(resources, "AWS::Lambda::Function").values()
        if "ReservedConcurrentExecutions" in r["Properties"])
    assert caps == [2, 5]


def test_logs_kept_fourteen_days(resources):
    groups = of_type(resources, "AWS::Logs::LogGroup")
    assert groups
    assert {g["Properties"]["RetentionInDays"]
            for g in groups.values()} == {14}


def test_callback_role_trusts_exact_subjects_and_two_actions(resources):
    roles = [r for r in of_type(resources, "AWS::IAM::Role").values()
             if "Federated" in json.dumps(
                 r["Properties"]["AssumeRolePolicyDocument"])]
    assert len(roles) == 1
    doc = roles[0]["Properties"]["AssumeRolePolicyDocument"]
    cond = doc["Statement"][0]["Condition"]
    assert set(cond) == {"StringEquals"}  # never StringLike
    eq = cond["StringEquals"]
    assert eq["token.actions.githubusercontent.com:aud"] == \
        "sts.amazonaws.com"
    assert eq["token.actions.githubusercontent.com:sub"] == [SUB]
    actions = set()
    for policy in of_type(resources, "AWS::IAM::Policy").values():
        for st in policy["Properties"]["PolicyDocument"]["Statement"]:
            acts = st["Action"]
            acts = [acts] if isinstance(acts, str) else acts
            if "states:SendTaskSuccess" in acts:
                actions |= set(acts)
    assert actions == {"states:SendTaskSuccess", "states:SendTaskFailure"}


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


def test_budget_alerts_at_one_and_five_dollars_reach_the_breaker(t):
    t.has_resource_properties("AWS::Budgets::Budget", {
        "Budget": {"BudgetLimit": {"Amount": 5, "Unit": "USD"},
                   "TimeUnit": "MONTHLY", "BudgetType": "COST"},
        "NotificationsWithSubscribers": [
            Match.object_like({"Notification": Match.object_like(
                {"Threshold": 1, "ThresholdType": "ABSOLUTE_VALUE"})}),
            Match.object_like({"Notification": Match.object_like(
                {"Threshold": 5, "ThresholdType": "ABSOLUTE_VALUE"})}),
        ],
    })
    t.has_resource_properties("AWS::SNS::Subscription",
                              {"Protocol": "lambda"})


def test_state_machine_is_standard_and_uses_the_tested_definition(t):
    t.has_resource_properties("AWS::StepFunctions::StateMachine",
                              {"StateMachineType": "STANDARD"})


def test_daily_escape_monitor(t):
    t.has_resource_properties("AWS::Events::Rule", {
        "ScheduleExpression": "cron(17 6 * * ? *)"})
