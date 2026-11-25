"""Fakes for the Lambda handler tests: SSM, Step Functions, tables."""

from __future__ import annotations

import hashlib
import hmac
import json
from types import SimpleNamespace
from typing import Any

from changeworks.lambdas.common import Params, Secrets
from changeworks.state.dynamo import DynamoTable
from changeworks.state.table import TableLike

PREFIX = "/changeworks"
REGION = "us-east-1"
TOKEN = "AQB4AAAAKgAAAAMAAAAA" + "t" * 40  # a stand-in task token
NONCE = "n" * 43


class ParameterNotFound(Exception):
    pass


class FakeSSM:
    """``get_parameter`` over a dict, counting reads."""

    def __init__(self, values: dict[str, str] | None = None) -> None:
        self.values = dict(values or {})
        self.reads: list[tuple[str, bool]] = []
        self.fail: Exception | None = None
        self.exceptions = SimpleNamespace(ParameterNotFound=ParameterNotFound)

    def get_parameter(self, Name: str, WithDecryption: bool = False) -> Any:
        self.reads.append((Name, WithDecryption))
        if self.fail is not None:
            raise self.fail
        if Name not in self.values:
            raise ParameterNotFound(Name)
        return {"Parameter": {"Name": Name, "Value": self.values[Name]}}


def params(
    *,
    pause: str | None = "false",
    approvers: list[str] | None = None,
    models: dict[str, Any] | None = None,
    caps: dict[str, Any] | None = None,
    **secrets: str,
) -> Params:
    values: dict[str, str] = {}
    if pause is not None:
        values[f"{PREFIX}/pause"] = pause
    values[f"{PREFIX}/approvers"] = json.dumps(
        ["maintainer"] if approvers is None else approvers
    )
    if models is not None:
        values[f"{PREFIX}/models"] = json.dumps(models)
    if caps is not None:
        values[f"{PREFIX}/caps"] = json.dumps(caps)
    for name, value in secrets.items():
        values[f"{PREFIX}/secret/{name.replace('_', '-')}"] = value
    return Params(FakeSSM(values), PREFIX)


def secrets_for(role: str, p: Params) -> Secrets:
    return Secrets(p.ssm, PREFIX, role)


class ClientError(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.response = {"Error": {"Code": code, "Message": "x"}}


class FakeSfn:
    """Records Step Functions calls; ``gone`` tokens raise TaskTimedOut."""

    def __init__(self) -> None:
        self.success: list[tuple[str, dict[str, Any]]] = []
        self.failure: list[tuple[str, str, str]] = []
        self.started: list[dict[str, Any]] = []
        self.gone: set[str] = set()
        self.names: set[str] = set()

    def send_task_success(self, taskToken: str, output: str) -> None:
        if taskToken in self.gone:
            raise ClientError("TaskTimedOut")
        self.success.append((taskToken, json.loads(output)))

    def send_task_failure(
        self, taskToken: str, error: str, cause: str
    ) -> None:
        self.failure.append((taskToken, error, cause))

    def start_execution(
        self, stateMachineArn: str, name: str, input: str
    ) -> dict[str, str]:
        if name in self.names:
            raise ClientError("ExecutionAlreadyExists")
        self.names.add(name)
        self.started.append(
            {"arn": stateMachineArn, "name": name, "input": json.loads(input)}
        )
        return {"executionArn": f"{stateMachineArn}:{name}"}


def sign(secret: bytes, body: bytes) -> str:
    return "sha256=" + hmac.new(secret, body, hashlib.sha256).hexdigest()


def create_table(client: Any, name: str = "changeworks") -> None:
    client.create_table(
        TableName=name,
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


def scan(table: TableLike) -> list[dict[str, Any]]:
    """Every item of either table kind."""
    if isinstance(table, DynamoTable):
        return table.scan()
    return [dict(v) for v in table._items.values()]  # type: ignore[attr-defined]
