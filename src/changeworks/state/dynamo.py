"""The factory's single DynamoDB table behind :class:`TableLike`.

Same semantics as the in-memory :class:`~changeworks.state.table.Table`,
so the ledger (and every stage) runs unchanged on either. The table is
the one ``infra/stack.py`` creates: string ``pk`` and ``sk``, TTL
attribute ``ttl``.

How each operation maps to DynamoDB:

- ``get`` is ``GetItem`` with ``ConsistentRead=True``: a stage that has
  just written must read its own write, as it does in memory.
- ``put`` is ``PutItem``; with ``condition="attribute_not_exists"`` it
  carries ``ConditionExpression attribute_not_exists(pk)`` and a failed
  check raises :class:`ConditionFailed` (``index`` None).
- ``transact`` is one ``TransactWriteItems`` of ``Update`` operations,
  each ``SET remaining = remaining - :r``. Every write carries
  ``attribute_exists(remaining)`` (the in-memory table refuses a missing
  item or a missing ``remaining``); a conditional write carries
  ``remaining >= :r`` instead, which implies it. A cancelled transaction
  whose reasons include ``ConditionalCheckFailed`` raises
  :class:`ConditionFailed` with the index of the first such reason.

Rules decided here (the protocol is silent):

- **Validation happens before any call**, with the in-memory table's
  rules and messages: unsupported put conditions and missing or empty
  ``pk``/``sk`` are ``ValueError``; a float anywhere in an item is
  ``TypeError`` (the in-memory table checks top-level values; boto3's
  serializer refuses nested floats too, so the rule is the same in
  practice); 0 or more than 100 writes, or two writes on one key, are
  ``ValueError``.
- **Numbers come back as Decimal.** An int written in memory reads back
  as that int; here it reads back as an equal Decimal. Callers compare
  numbers by value, never by type.
- **Other cancellations are not condition failures.** A transaction
  cancelled for ``TransactionConflict``, throttling or validation is
  re-raised as boto3's ``ClientError``: retrying is the caller's (or
  Step Functions') job, and it must not be mistaken for "over budget".
- **The cancellation index** is read from ``CancellationReasons``; if a
  response lacks them, it is parsed from the error message's
  ``[None, ConditionalCheckFailed]`` list, as DynamoDB prints it.
- ``scan`` exists for tests and the ``history`` export only; stages
  never scan.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping, Sequence
from decimal import Decimal
from typing import Any, Literal

from boto3.dynamodb.types import TypeDeserializer, TypeSerializer
from botocore.exceptions import ClientError

from changeworks.state.table import (
    IF_ABSENT,
    MAX_TRANSACT_ITEMS,
    ConditionFailed,
    Decrement,
    Item,
)

CONDITIONAL_FAILED = "ConditionalCheckFailed"
_REASONS_RE = re.compile(r"\[([A-Za-z, ]+)\]")

_serializer = TypeSerializer()
_deserializer = TypeDeserializer()


def serialize(item: Mapping[str, Any]) -> dict[str, Any]:
    """A plain item as DynamoDB attribute values (floats refused)."""
    _no_floats(item)
    return {key: _serializer.serialize(value) for key, value in item.items()}


def deserialize(raw: Mapping[str, Any]) -> Item:
    """DynamoDB attribute values as a plain item (numbers as Decimal)."""
    return {
        key: _deserializer.deserialize(value) for key, value in raw.items()
    }


class DynamoTable:
    """:class:`TableLike` on one DynamoDB table via a boto3 client.

    ``client`` is a low-level ``boto3.client("dynamodb")``; it is
    injected so tests pass a moto-backed one and Lambdas reuse theirs.
    """

    def __init__(self, table_name: str, client: Any) -> None:
        if not table_name:
            raise ValueError("a table name is required")
        self.name = table_name
        self._client = client

    def get(self, pk: str, sk: str) -> Item | None:
        response = self._client.get_item(
            TableName=self.name,
            Key=_key_attrs(pk, sk),
            ConsistentRead=True,
        )
        raw = response.get("Item")
        return deserialize(raw) if raw is not None else None

    def put(
        self,
        item: Item,
        condition: Literal["attribute_not_exists"] | None = None,
    ) -> None:
        if condition not in (None, IF_ABSENT):
            raise ValueError(f"unsupported put condition: {condition!r}")
        key = _key(item)
        for value in item.values():
            if isinstance(value, float):
                raise TypeError("floats are not stored; use Decimal")
        request: dict[str, Any] = {
            "TableName": self.name,
            "Item": serialize(item),
        }
        if condition == IF_ABSENT:
            request["ConditionExpression"] = "attribute_not_exists(pk)"
        try:
            self._client.put_item(**request)
        except ClientError as exc:
            if _code(exc) == "ConditionalCheckFailedException":
                raise ConditionFailed(f"item {key} already exists") from exc
            raise

    def transact(self, writes: Sequence[Decrement]) -> None:
        if not 1 <= len(writes) <= MAX_TRANSACT_ITEMS:
            raise ValueError(
                f"a transaction takes 1..{MAX_TRANSACT_ITEMS} writes"
            )
        keys = [(w.pk, w.sk) for w in writes]
        if len(set(keys)) != len(keys):
            raise ValueError("two writes in one transaction share a key")
        items = [self._update(write) for write in writes]
        try:
            self._client.transact_write_items(TransactItems=items)
        except ClientError as exc:
            if _code(exc) != "TransactionCanceledException":
                raise
            index = _failed_index(exc)
            if index is None:
                raise
            write = writes[index]
            raise ConditionFailed(
                f"item {(write.pk, write.sk)}: condition failed "
                f"(remaining < {write.amount} or no such item)",
                index,
            ) from exc

    def query(self, pk: str) -> list[Item]:
        """Every item in one partition, consistently read."""
        request: dict[str, Any] = {
            "TableName": self.name,
            "KeyConditionExpression": "pk = :pk",
            "ExpressionAttributeValues": {":pk": {"S": pk}},
            "ConsistentRead": True,
        }
        items: list[Item] = []
        while True:
            response = self._client.query(**request)
            items.extend(deserialize(raw) for raw in response.get("Items", []))
            last = response.get("LastEvaluatedKey")
            if not last:
                return items
            request["ExclusiveStartKey"] = last

    def scan(self) -> list[Item]:
        """Every item (tests and exports only; stages never scan)."""
        return list(self._scan())

    def _scan(self) -> Iterator[Item]:
        request: dict[str, Any] = {"TableName": self.name}
        while True:
            response = self._client.scan(**request)
            for raw in response.get("Items", []):
                yield deserialize(raw)
            last = response.get("LastEvaluatedKey")
            if not last:
                return
            request["ExclusiveStartKey"] = last

    def _update(self, write: Decrement) -> dict[str, Any]:
        condition = (
            "remaining >= :r"
            if write.conditional
            else "attribute_exists(remaining)"
        )
        return {
            "Update": {
                "TableName": self.name,
                "Key": _key_attrs(write.pk, write.sk),
                "UpdateExpression": "SET remaining = remaining - :r",
                "ConditionExpression": condition,
                "ExpressionAttributeValues": {
                    ":r": _serializer.serialize(Decimal(write.amount))
                },
            }
        }


def _key(item: Item) -> tuple[str, str]:
    pk, sk = item.get("pk"), item.get("sk")
    if not isinstance(pk, str) or not isinstance(sk, str) or not pk or not sk:
        raise ValueError("an item needs non-empty string pk and sk")
    return (pk, sk)


def _key_attrs(pk: str, sk: str) -> dict[str, Any]:
    _key({"pk": pk, "sk": sk})
    return {"pk": {"S": pk}, "sk": {"S": sk}}


def _no_floats(value: Any) -> None:
    if isinstance(value, float):
        raise TypeError("floats are not stored; use Decimal")
    if isinstance(value, Mapping):
        for inner in value.values():
            _no_floats(inner)
    elif isinstance(value, (list, tuple, set, frozenset)):
        for inner in value:
            _no_floats(inner)


def _code(exc: ClientError) -> str:
    return str(exc.response.get("Error", {}).get("Code", ""))


def _failed_index(exc: ClientError) -> int | None:
    """Index of the first ``ConditionalCheckFailed`` cancellation."""
    reasons = exc.response.get("CancellationReasons")
    codes: list[str]
    if isinstance(reasons, list) and reasons:
        codes = [str(r.get("Code", "")) for r in reasons]
    else:
        message = str(exc.response.get("Error", {}).get("Message", ""))
        match = _REASONS_RE.search(message)
        if match is None:
            return None
        codes = [part.strip() for part in match.group(1).split(",")]
    for index, code in enumerate(codes):
        if code == CONDITIONAL_FAILED:
            return index
    return None
