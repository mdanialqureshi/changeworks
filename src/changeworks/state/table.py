"""A tiny in-memory stand-in for the factory's DynamoDB single table.

Only what the ledger needs: ``get``, a conditional ``put`` and an
all-or-nothing ``transact`` of counter updates. A boto3-backed table will
satisfy the same :class:`TableLike` protocol later.

Rules this stand-in fixes (mirroring DynamoDB):

- Items are keyed by ``(pk, sk)``; values are copied on the way in and
  out, so callers never alias stored state.
- Numbers are :class:`~decimal.Decimal` (as boto3 returns them). Floats
  are refused: money is counted in exact decimals, never binary floats.
- ``put(item, condition="attribute_not_exists")`` writes only if no item
  has that key; it is the only condition ``put`` supports.
- ``transact`` takes 1..100 :class:`Decrement` writes on distinct keys
  (DynamoDB rejects two operations on one item in a transaction). Every
  write needs its item to exist (``attribute_exists(pk)``). A conditional
  write also needs ``remaining >= :r``. If any condition fails, nothing is
  written and :class:`ConditionFailed` names the first failing write.
"""

from __future__ import annotations

import copy
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal, Protocol

IF_ABSENT: Literal["attribute_not_exists"] = "attribute_not_exists"
MAX_TRANSACT_ITEMS = 100

Item = dict[str, Any]


class ConditionFailed(Exception):
    """A condition on ``put`` or ``transact`` did not hold.

    ``index`` is the position of the first failing write in a transaction
    (``None`` for ``put``), like DynamoDB's cancellation reasons.
    """

    def __init__(self, message: str, index: int | None = None) -> None:
        super().__init__(message)
        self.index = index


def to_decimal(value: Decimal | int | str) -> Decimal:
    """Exact decimal from an int, str or Decimal; floats are refused."""
    if isinstance(value, (bool, float)):
        raise TypeError(f"use Decimal, int or str, not {type(value)!r}")
    result = Decimal(value)
    if not result.is_finite():
        raise ValueError(f"not a finite number: {value!r}")
    return result


@dataclass(frozen=True)
class Decrement:
    """``SET remaining = remaining - :r`` on one item.

    With ``conditional=True`` (the default) the write also carries
    ``ConditionExpression remaining >= :r``. Refunds are decrements by a
    negative amount with ``conditional=False``.
    """

    pk: str
    sk: str
    amount: Decimal
    conditional: bool = True

    def __post_init__(self) -> None:
        object.__setattr__(self, "amount", to_decimal(self.amount))


class TableLike(Protocol):
    """What the ledger needs from a table (in-memory or DynamoDB)."""

    def get(self, pk: str, sk: str) -> Item | None: ...

    def put(
        self,
        item: Item,
        condition: Literal["attribute_not_exists"] | None = None,
    ) -> None: ...

    def transact(self, writes: Sequence[Decrement]) -> None: ...


class Table:
    """In-memory single table. Not thread-safe; tests and local runs."""

    def __init__(self) -> None:
        self._items: dict[tuple[str, str], Item] = {}

    def get(self, pk: str, sk: str) -> Item | None:
        item = self._items.get((pk, sk))
        return copy.deepcopy(item) if item is not None else None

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
        if condition == IF_ABSENT and key in self._items:
            raise ConditionFailed(f"item {key} already exists")
        self._items[key] = copy.deepcopy(item)

    def query(self, pk: str) -> list[Item]:
        """Every item in one partition, in sort-key order."""
        return [
            copy.deepcopy(item)
            for (p, _), item in sorted(self._items.items())
            if p == pk
        ]

    def scan(self) -> list[Item]:
        """Every item, in key order (as :meth:`DynamoTable.scan`)."""
        return [copy.deepcopy(item) for _, item in sorted(self._items.items())]

    def transact(self, writes: Sequence[Decrement]) -> None:
        if not 1 <= len(writes) <= MAX_TRANSACT_ITEMS:
            raise ValueError(
                f"a transaction takes 1..{MAX_TRANSACT_ITEMS} writes"
            )
        keys = [(w.pk, w.sk) for w in writes]
        if len(set(keys)) != len(keys):
            raise ValueError("two writes in one transaction share a key")
        updated: dict[tuple[str, str], Decimal] = {}
        for index, write in enumerate(writes):
            key = (write.pk, write.sk)
            item = self._items.get(key)
            if item is None or "remaining" not in item:
                raise ConditionFailed(f"item {key} does not exist", index)
            remaining = to_decimal(item["remaining"])
            if write.conditional and remaining < write.amount:
                raise ConditionFailed(
                    f"item {key}: remaining {remaining} < {write.amount}",
                    index,
                )
            updated[key] = remaining - write.amount
        for key, remaining in updated.items():
            self._items[key]["remaining"] = remaining


def _key(item: Item) -> tuple[str, str]:
    pk, sk = item.get("pk"), item.get("sk")
    if not isinstance(pk, str) or not isinstance(sk, str) or not pk or not sk:
        raise ValueError("an item needs non-empty string pk and sk")
    return (pk, sk)
