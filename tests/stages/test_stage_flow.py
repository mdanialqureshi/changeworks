"""One item from intake to record, on the in-memory table and on DynamoDB.

The other Lambdas (ledger, gate, dispatch, report) are played by table
writes in the shapes the key table in ``stages/__init__.py`` documents.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

import boto3
import pytest
from moto import mock_aws
from stagekit import (
    BASE,
    BUG_PATCH,
    EXECUTION,
    HEAD,
    ITEM,
    NOW,
    PK,
    RUN,
    TREE,
    FakeGitHub,
    approve_review,
    seed_ready,
    spec_json,
    triage_json,
)

from changeworks.stages import (
    MERGE,
    META,
    RECORD,
    RESERVATION,
    SPEC,
    approval_sk,
    attempt_sk,
    review_sk,
    verify_sk,
)
from changeworks.stages.intake import intake
from changeworks.stages.merge import merge, route
from changeworks.stages.publish import publish
from changeworks.stages.record import record
from changeworks.stages.review import review
from changeworks.stages.spec import spec
from changeworks.state.dynamo import DynamoTable
from changeworks.state.ledger import (
    RUNS_PK,
    Route,
    day_key,
    remaining,
    reserve,
)
from changeworks.state.table import Table, TableLike


@pytest.fixture(params=["memory", "dynamo"])
def table(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> Iterator[TableLike]:
    if request.param == "memory":
        yield Table()
        return
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    with mock_aws():
        client = boto3.client("dynamodb", region_name="us-east-1")
        client.create_table(
            TableName="changeworks",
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
        yield DynamoTable("changeworks", client)


def put(table: TableLike, pk: str, sk: str, **fields: Any) -> None:
    table.put({"pk": pk, "sk": sk, **fields})


def test_bug_from_label_to_merge(table: TableLike) -> None:
    gh = FakeGitHub()
    seed_ready(table)

    assert intake(
        ITEM, table, gh, triager=lambda p, s: triage_json(), now=NOW
    ) == {"outcome": "accept"}

    held = reserve(table, Route.PLAN, "2026-11-25", "2026-11")
    put(table, RUN, RESERVATION, **held.model_dump(mode="json"))

    result = spec(ITEM, table, gh, drafter=lambda p, s: spec_json(), now=NOW)
    stored = table.get(PK, SPEC)
    assert result["spec8"] == stored["spec8"]

    # gate (Gate 1), report (implement), report (verify + review)
    put(
        table,
        PK,
        approval_sk("gate1"),
        login="maintainer",
        spec_hash=stored["spec_hash"],
    )
    put(
        table,
        RUN,
        attempt_sk(1),
        patch=BUG_PATCH,
        spec_hash=stored["spec_hash"],
        engine="claude-code",
        model="claude-haiku-5-5",
        billing_mode="subscription",
        paid_usd=0,
        list_usd="0.05",
    )
    put(table, RUN, verify_sk(1, 0), outcome="pass", tree=TREE, base_sha=BASE)
    put(
        table,
        RUN,
        review_sk(1, 0),
        raw=json.dumps({"summary": "fine", "findings": []}),
    )

    assert review(ITEM, 0, 1, table, now=NOW)["outcome"] == "pass"
    assert publish(ITEM, 0, 1, table, gh, now=NOW) == {
        "outcome": "ok",
        "pr": 12,
    }
    assert route(ITEM, table, gh, reviewers=["maintainer"], now=NOW) == {
        "outcome": "gate2"
    }

    # gate (Gate 2): the approval the webhook delivered
    put(
        table,
        PK,
        approval_sk("gate2"),
        login="maintainer",
        state="approved",
        commit_id=HEAD,
    )
    gh.reviews = [approve_review()]

    assert merge(ITEM, table, gh, allowlist={"maintainer"}, now=NOW) == {
        "outcome": "merged",
        "pr": 12,
    }
    assert record(ITEM, "merged", table, gh, now=NOW) == {
        "outcome": "recorded",
        "status": "done",
    }

    assert table.get(PK, MERGE)["sha"] == gh.merged_sha
    assert table.get(PK, META)["status"] == "done"
    run = table.get(RUN, RECORD)
    assert run["execution"] == EXECUTION and run["pr"] == 12
    assert remaining(table, RUNS_PK, day_key("2026-11-25")) == 39
    assert "factory:done" in gh.labels and "type:bug" in gh.labels
    assert gh.check_runs == [(HEAD, "success")]
    names = gh.names()
    assert names.index("create_check_run") < names.index("merge_pull")
