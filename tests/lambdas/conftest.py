"""The table fixture every Lambda test can take (memory and moto)."""

from __future__ import annotations

from collections.abc import Iterator

import boto3
import pytest
from lambdakit import REGION, create_table
from moto import mock_aws

from changeworks.state.dynamo import DynamoTable
from changeworks.state.table import Table, TableLike


@pytest.fixture(params=["memory", "dynamo"])
def any_table(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> Iterator[TableLike]:
    """The in-memory table and the moto DynamoDB one."""
    if request.param == "memory":
        yield Table()
        return
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    with mock_aws():
        client = boto3.client("dynamodb", region_name=REGION)
        create_table(client)
        yield DynamoTable("changeworks", client)
