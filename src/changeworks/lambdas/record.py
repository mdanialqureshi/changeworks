"""``Record``: settle the ledger, write the run's record, emit metrics.

DESIGN §2.2 step 11, §2.7. Input: ``{"stage": "record", "item", "stop"}``.
Runs :func:`changeworks.stages.record.record`. Every path ends here, so
it has no kill-switch check: a paused item must still settle.

Rules decided here (the design is silent):

- **Labels need GitHub.** ``record`` mirrors the issue's labels, but
  ``SECRET_READERS`` gives this function no ``app-key``. Until it does,
  the labels are not mirrored here (:class:`NoLabels` stands in for
  GitHub and the log says so); the ledger, ``META`` and ``RECORD`` are
  written as usual. When the stack grants ``app-key`` to ``record``,
  the real client is used with no code change.
- **Metrics** (``Merged``, ``NeedsHuman``, ``Failed``) are emitted only
  the first time a ``RECORD`` is written for the execution, so the
  five retries Step Functions allows never count twice.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from changeworks.lambdas import common
from changeworks.stages import RECORD, ItemRef, get_fields
from changeworks.stages.record import record
from changeworks.state.table import TableLike


@dataclass
class _Issue:
    labels: tuple[str, ...] = ()


@dataclass
class NoLabels:
    """A GitHub stand-in that reads no labels and writes none."""

    skipped: list[str] = field(default_factory=list)

    def get_issue(self, number: int) -> _Issue:
        return _Issue()

    def add_labels(self, number: int, labels: Iterable[str]) -> None:
        self.skipped.extend(sorted(labels))

    def remove_label(self, number: int, label: str) -> None:
        self.skipped.append(f"-{label}")


def run(
    event: dict[str, Any],
    *,
    table: TableLike,
    gh: Callable[[], Any],
    now: Callable[[], datetime] = common.utc_now,
    metric: Callable[..., Any] = common.emit,
) -> dict[str, Any]:
    stop = event.get("stop")
    if not isinstance(stop, str) or not stop:
        stop = "failed"  # a state that set no stop still settles
    ref = ItemRef.from_event(event["item"])
    first = get_fields(table, ref.run, RECORD).get("execution") is None
    result = record(dict(event["item"]), stop[:64], table, gh(), now=now())
    if first:
        status = result.get("status")
        values = {}
        if stop == "merged":
            values["Merged"] = 1
        elif stop == "needs_human":
            values["NeedsHuman"] = 1
        if status == "failed":
            values["Failed"] = 1
        metric(values)
    return result


def may_read_app_key() -> bool:
    """True once the stack lets ``record`` read ``app-key``."""
    return "app-key" in common.SECRET_READERS.get("record", ())


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    if may_read_app_key():
        secrets = common.secrets("record")

        def gh() -> Any:
            return common.github(event["item"], secrets)

    else:
        common.log("labels_not_mirrored", reason="record holds no app-key")
        gh = NoLabels
    result = run(event, table=common.table(), gh=gh)
    common.log("record", **common.stage_keys(event), outcome=result)
    return common.plain(result)
