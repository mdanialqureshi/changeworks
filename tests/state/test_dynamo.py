"""DynamoTable: the in-memory table's semantics on DynamoDB (moto).

Every scenario in ``tests/test_ledger.py`` runs against both tables
through one parametrised fixture, and the final contents of every table
a scenario created must be identical between the two.
"""

from __future__ import annotations

import importlib
import itertools
import uuid
from collections.abc import Callable, Iterator
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import boto3
import pytest
from botocore.exceptions import ClientError
from moto import mock_aws

from changeworks.state import ledger
from changeworks.state.dynamo import DynamoTable, deserialize, serialize
from changeworks.state.table import (
    IF_ABSENT,
    ConditionFailed,
    Decrement,
    Table,
    TableLike,
)

ledger_tests = importlib.import_module("tests.test_ledger")

SCENARIOS = sorted(
    name
    for name in dir(ledger_tests)
    if name.startswith("test_") and callable(getattr(ledger_tests, name))
)
D = Decimal
REGION = "us-east-1"


# --- fixtures ----------------------------------------------------------


def create_table(client: Any, name: str) -> None:
    """The table as infra/stack.py creates it: pk/sk strings, TTL."""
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
        ProvisionedThroughput={
            "ReadCapacityUnits": 5,
            "WriteCapacityUnits": 5,
        },
    )
    client.update_time_to_live(
        TableName=name,
        TimeToLiveSpecification={"Enabled": True, "AttributeName": "ttl"},
    )


@pytest.fixture
def dynamo_client(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", REGION)
    with mock_aws():
        yield boto3.client("dynamodb", region_name=REGION)


@pytest.fixture
def dynamo(dynamo_client: Any) -> DynamoTable:
    create_table(dynamo_client, "changeworks")
    return DynamoTable("changeworks", dynamo_client)


def snapshot_any(table: TableLike) -> dict[tuple[str, str], dict]:
    """``snapshot`` from test_ledger, for either table."""
    if isinstance(table, DynamoTable):
        return {(i["pk"], i["sk"]): dict(i) for i in table.scan()}
    return {k: dict(v) for k, v in table._items.items()}  # type: ignore[attr-defined]


def normalise(value: Any) -> Any:
    """Numbers as Decimal, recursively: DynamoDB returns ints as Decimal."""
    if isinstance(value, bool) or value is None or isinstance(value, str):
        return value
    if isinstance(value, (int, Decimal)):
        return Decimal(value)
    if isinstance(value, dict):
        return {k: normalise(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [normalise(v) for v in value]
    return value


Backend = Callable[[], TableLike]


@pytest.fixture(params=["memory", "dynamo"])
def backend(
    request: pytest.FixtureRequest, dynamo_client: Any
) -> tuple[str, Backend, list[TableLike]]:
    """A factory for fresh, empty tables of one kind, and what it made."""
    made: list[TableLike] = []
    counter = itertools.count()

    def fresh() -> TableLike:
        table: TableLike
        if request.param == "memory":
            table = Table()
        else:
            name = f"t{next(counter)}"
            create_table(dynamo_client, name)
            table = DynamoTable(name, dynamo_client)
        made.append(table)
        return table

    return request.param, fresh, made


def run_scenario(
    name: str, fresh: Backend, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Run one test_ledger scenario with ``Table`` swapped for ``fresh``.

    Reservation ids are made deterministic so both backends write the
    same ``LEDGER#settled`` keys (only the ledger's ``uuid`` is
    replaced: boto3 and moto use the real one).
    """
    ids = itertools.count(1)
    monkeypatch.setattr(ledger_tests, "Table", fresh)
    monkeypatch.setattr(ledger_tests, "snapshot", snapshot_any)
    fake = SimpleNamespace(uuid4=lambda: uuid.UUID(int=next(ids)))
    monkeypatch.setattr(ledger, "uuid", fake)
    getattr(ledger_tests, name)()


# --- every ledger scenario, both tables --------------------------------


def test_scenarios_were_found() -> None:
    assert len(SCENARIOS) >= 30
    assert "test_transact_is_all_or_nothing" in SCENARIOS
    assert "test_plan_runs_per_day_exactly_40_then_refused" in SCENARIOS


@pytest.mark.parametrize("name", SCENARIOS)
def test_ledger_scenario_passes_on_backend(
    name: str,
    backend: tuple[str, Backend, list[TableLike]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, fresh, _ = backend
    run_scenario(name, fresh, monkeypatch)


@pytest.mark.parametrize("name", SCENARIOS)
def test_ledger_scenario_leaves_identical_tables(
    name: str, dynamo_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    results: dict[str, list[Any]] = {}
    for kind in ("memory", "dynamo"):
        made: list[TableLike] = []
        counter = itertools.count()

        def fresh(
            kind: str = kind,
            made: list[TableLike] = made,
            counter: Any = counter,
        ) -> Any:
            if kind == "memory":
                table: TableLike = Table()
            else:
                table_name = f"{kind}{next(counter)}"
                create_table(dynamo_client, table_name)
                table = DynamoTable(table_name, dynamo_client)
            made.append(table)
            return table

        with monkeypatch.context() as patch:
            run_scenario(name, fresh, patch)
        results[kind] = [normalise(snapshot_any(t)) for t in made]
    assert results["memory"] == results["dynamo"]


# --- DynamoTable directly ----------------------------------------------


def test_satisfies_protocol(dynamo: DynamoTable) -> None:
    table: TableLike = dynamo
    assert table.get("nope", "nope") is None


def test_round_trip_keeps_types_and_numbers_come_back_decimal(
    dynamo: DynamoTable,
) -> None:
    item = {
        "pk": "ITEM#1#2",
        "sk": "META",
        "n": 3,
        "usd": D("0.000001"),
        "flag": True,
        "none": None,
        "text": "",
        "nested": {"list": [1, "a", {"x": D("2.5")}]},
    }
    dynamo.put(item)
    got = dynamo.get("ITEM#1#2", "META")
    assert got == normalise(item)
    assert isinstance(got["n"], Decimal)
    assert got["usd"] == D("0.000001")


def test_put_overwrites_without_condition(dynamo: DynamoTable) -> None:
    dynamo.put({"pk": "A", "sk": "B", "v": 1})
    dynamo.put({"pk": "A", "sk": "B", "w": 2})
    assert dynamo.get("A", "B") == {"pk": "A", "sk": "B", "w": D(2)}


def test_put_if_absent_raises_condition_failed_without_index(
    dynamo: DynamoTable,
) -> None:
    dynamo.put({"pk": "A", "sk": "B", "v": 1}, condition=IF_ABSENT)
    with pytest.raises(ConditionFailed) as info:
        dynamo.put({"pk": "A", "sk": "B", "v": 2}, condition=IF_ABSENT)
    assert info.value.index is None
    assert dynamo.get("A", "B")["v"] == 1


def test_nested_float_is_refused_before_any_call() -> None:
    client = StubClient()
    table = DynamoTable("t", client)
    with pytest.raises(TypeError):
        table.put({"pk": "A", "sk": "B", "m": {"x": [0.1]}})
    with pytest.raises(TypeError):
        table.put({"pk": "A", "sk": "B", "x": 0.5})
    assert client.calls == []


def test_bad_keys_and_conditions_are_refused_before_any_call() -> None:
    client = StubClient()
    table = DynamoTable("t", client)
    with pytest.raises(ValueError):
        table.put({"pk": "A"})
    with pytest.raises(ValueError):
        table.put({"pk": "", "sk": "B"})
    with pytest.raises(ValueError):
        table.put({"pk": "A", "sk": "B"}, condition="remaining > 0")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        table.get("A", "")
    with pytest.raises(ValueError):
        table.transact([])
    with pytest.raises(ValueError):
        table.transact([Decrement("A", "1", D(1))] * 2)
    with pytest.raises(ValueError):
        table.transact([Decrement("A", str(i), D(1)) for i in range(101)])
    assert client.calls == []


def test_table_name_required() -> None:
    with pytest.raises(ValueError):
        DynamoTable("", StubClient())


def test_get_is_strongly_consistent() -> None:
    client = StubClient()
    DynamoTable("t", client).get("A", "B")
    (name, kwargs) = client.calls[0]
    assert name == "get_item"
    assert kwargs["ConsistentRead"] is True


def test_transact_sends_the_designed_expressions() -> None:
    client = StubClient()
    DynamoTable("t", client).transact(
        [
            Decrement("LEDGER#usd", "DAY#2026-11-25", D("0.25")),
            Decrement("LEDGER#usd", "MONTH#2026-11", D("-0.2"), False),
        ]
    )
    (name, kwargs) = client.calls[0]
    assert name == "transact_write_items"
    first, second = (t["Update"] for t in kwargs["TransactItems"])
    assert first["UpdateExpression"] == "SET remaining = remaining - :r"
    assert first["ConditionExpression"] == "remaining >= :r"
    assert first["ExpressionAttributeValues"] == {":r": {"N": "0.25"}}
    assert second["ConditionExpression"] == "attribute_exists(remaining)"
    assert second["ExpressionAttributeValues"] == {":r": {"N": "-0.2"}}


def test_transact_index_is_first_failing_write(dynamo: DynamoTable) -> None:
    for sk, left in (("1", 5), ("2", 1), ("3", 0)):
        dynamo.put({"pk": "A", "sk": sk, "remaining": D(left)})
    with pytest.raises(ConditionFailed) as info:
        dynamo.transact(
            [
                Decrement("A", "1", D(2)),
                Decrement("A", "2", D(2)),
                Decrement("A", "3", D(2)),
            ]
        )
    assert info.value.index == 1
    assert [dynamo.get("A", s)["remaining"] for s in "123"] == [5, 1, 0]


def test_transact_item_without_remaining_fails(dynamo: DynamoTable) -> None:
    dynamo.put({"pk": "A", "sk": "1", "other": 1})
    with pytest.raises(ConditionFailed) as info:
        dynamo.transact([Decrement("A", "1", D(-1), conditional=False)])
    assert info.value.index == 0
    assert dynamo.get("A", "1") == {"pk": "A", "sk": "1", "other": 1}


def test_transact_exact_remaining_succeeds(dynamo: DynamoTable) -> None:
    dynamo.put({"pk": "A", "sk": "1", "remaining": D("0.25")})
    dynamo.transact([Decrement("A", "1", D("0.25"))])
    assert dynamo.get("A", "1")["remaining"] == D(0)


def test_transaction_conflict_is_not_a_condition_failure() -> None:
    client = StubClient(
        transact_error=cancelled(
            [{"Code": "None"}, {"Code": "TransactionConflict"}]
        )
    )
    table = DynamoTable("t", client)
    with pytest.raises(ClientError) as info:
        table.transact([Decrement("A", "1", D(1)), Decrement("A", "2", D(1))])
    assert not isinstance(info.value, ConditionFailed)


def test_cancellation_index_parsed_from_message_when_reasons_missing() -> None:
    error = cancelled(
        None,
        message="Transaction cancelled, please refer cancellation reasons "
        "for specific reasons [None, None, ConditionalCheckFailed]",
    )
    table = DynamoTable("t", StubClient(transact_error=error))
    with pytest.raises(ConditionFailed) as info:
        table.transact([Decrement("A", str(i), D(1)) for i in range(3)])
    assert info.value.index == 2


def test_other_put_errors_are_re_raised() -> None:
    error = ClientError(
        {"Error": {"Code": "ProvisionedThroughputExceededException"}},
        "PutItem",
    )
    table = DynamoTable("t", StubClient(put_error=error))
    with pytest.raises(ClientError):
        table.put({"pk": "A", "sk": "B"}, condition=IF_ABSENT)


def test_scan_follows_pagination() -> None:
    pages = [
        {"Items": [serialize({"pk": "A", "sk": "1"})], "LastEvaluatedKey": 1},
        {"Items": [serialize({"pk": "A", "sk": "2"})]},
    ]
    client = StubClient(scan_pages=pages)
    items = DynamoTable("t", client).scan()
    assert [i["sk"] for i in items] == ["1", "2"]
    assert client.calls[1][1]["ExclusiveStartKey"] == 1


def test_ttl_attribute_is_plain_number(dynamo: DynamoTable) -> None:
    dynamo.put({"pk": "DELIVERY#abc", "sk": "DELIVERY", "ttl": 1_764_000_000})
    assert dynamo.get("DELIVERY#abc", "DELIVERY")["ttl"] == 1_764_000_000


def test_serialize_round_trip_helpers() -> None:
    item = {"pk": "A", "sk": "B", "n": D("1.5"), "l": ["x"]}
    assert deserialize(serialize(item)) == item
    with pytest.raises(TypeError):
        serialize({"x": 1.5})


# --- helpers -----------------------------------------------------------


def cancelled(
    reasons: list[dict[str, str]] | None, message: str = "cancelled"
) -> ClientError:
    response: dict[str, Any] = {
        "Error": {"Code": "TransactionCanceledException", "Message": message}
    }
    if reasons is not None:
        response["CancellationReasons"] = reasons
    return ClientError(response, "TransactWriteItems")  # type: ignore[arg-type]


class StubClient:
    """Records calls; raises or pages as told. No AWS."""

    def __init__(
        self,
        *,
        transact_error: ClientError | None = None,
        put_error: ClientError | None = None,
        scan_pages: list[dict[str, Any]] | None = None,
    ) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._transact_error = transact_error
        self._put_error = put_error
        self._pages = list(scan_pages or [])

    def get_item(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("get_item", kwargs))
        return {}

    def put_item(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("put_item", kwargs))
        if self._put_error is not None:
            raise self._put_error
        return {}

    def transact_write_items(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("transact_write_items", kwargs))
        if self._transact_error is not None:
            raise self._transact_error
        return {}

    def scan(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("scan", kwargs))
        return self._pages.pop(0)
