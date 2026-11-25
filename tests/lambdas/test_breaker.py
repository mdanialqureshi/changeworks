"""The breaker (DESIGN §2.1, §2.6 row 2, MJ-3; M8 "the breaker works")."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import boto3
import pytest
from moto import mock_aws

from changeworks.lambdas.breaker import CAUSE, trip

REGION = "us-east-1"
PARAM = "/changeworks/pause"
INGRESS = "changeworks-ingress"
ROLE = "arn:aws:iam::123456789012:role/sfn"
PASS = {
    "StartAt": "Hold",
    "States": {"Hold": {"Type": "Wait", "Seconds": 3600, "End": True}},
}


class NotFound(Exception):
    pass


class FakeLambda:
    def __init__(self, exists: bool = True) -> None:
        self.exists = exists
        self.reserved: int | None = 5
        self.exceptions = SimpleNamespace(ResourceNotFoundException=NotFound)

    def put_function_concurrency(
        self, FunctionName: str, ReservedConcurrentExecutions: int
    ) -> None:
        if not self.exists:
            raise NotFound(FunctionName)
        self.reserved = ReservedConcurrentExecutions


@pytest.fixture
def aws():
    with mock_aws():
        yield SimpleNamespace(
            ssm=boto3.client("ssm", region_name=REGION),
            sfn=boto3.client("stepfunctions", region_name=REGION),
        )


def machine(sfn: Any, running: int) -> str:
    arn = sfn.create_state_machine(
        name="changeworks-item", definition=json.dumps(PASS), roleArn=ROLE
    )["stateMachineArn"]
    for i in range(running):
        sfn.start_execution(stateMachineArn=arn, name=f"W-1-{i}-1")
    return arn


def run(aws, lam: FakeLambda, arn: str) -> dict:
    return trip(
        lam=lam,
        ssm=aws.ssm,
        sfn=aws.sfn,
        ingress=INGRESS,
        pause_param=PARAM,
        machine_arn=arn,
    )


def test_it_closes_the_door_pauses_and_stops_everything(aws):
    aws.ssm.put_parameter(Name=PARAM, Value="false", Type="String")
    arn = machine(aws.sfn, running=2)
    lam = FakeLambda()
    done = run(aws, lam, arn)
    assert lam.reserved == 0
    assert aws.ssm.get_parameter(Name=PARAM)["Parameter"]["Value"] == "true"
    assert sorted(done["executions"]) == ["W-1-0-1", "W-1-1-1"]
    stopped = aws.sfn.list_executions(
        stateMachineArn=arn, statusFilter="ABORTED"
    )["executions"]
    assert len(stopped) == 2
    detail = aws.sfn.describe_execution(
        executionArn=stopped[0]["executionArn"]
    )
    assert detail.get("cause", CAUSE) == CAUSE


def test_guard_alone_before_the_main_stack_is_not_an_error(aws):
    arn = "arn:aws:states:us-east-1:123456789012:stateMachine:changeworks-item"
    done = run(aws, FakeLambda(exists=False), arn)
    assert done == {
        "ingress": "absent",
        "pause": "absent",
        "executions": "absent",
    }
    # it never creates the parameter the next deploy would collide with
    with pytest.raises(aws.ssm.exceptions.ParameterNotFound):
        aws.ssm.get_parameter(Name=PARAM)


def test_one_failing_step_does_not_stop_the_others(aws):
    aws.ssm.put_parameter(Name=PARAM, Value="false", Type="String")
    arn = machine(aws.sfn, running=1)

    class Broken(FakeLambda):
        def put_function_concurrency(self, **_: Any) -> None:
            raise RuntimeError("throttled")

    done = run(aws, Broken(), arn)
    assert done["ingress"] == "error: RuntimeError"
    assert done["pause"] == "true"
    assert done["executions"] == ["W-1-0-1"]


def test_firing_twice_leaves_the_same_state(aws):
    aws.ssm.put_parameter(Name=PARAM, Value="false", Type="String")
    arn = machine(aws.sfn, running=1)
    lam = FakeLambda()
    run(aws, lam, arn)
    again = run(aws, lam, arn)
    assert again == {
        "ingress": "concurrency 0",
        "pause": "true",
        "executions": [],
    }
