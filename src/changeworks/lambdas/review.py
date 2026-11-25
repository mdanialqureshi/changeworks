"""The ``Review`` state: decide on the review the verify run returned.

DESIGN §2.2 step 8. Input: ``_keys("review")``.
:func:`changeworks.stages.review.review` parses the raw output ``store``
kept at ``RUN#<execution>`` / ``REVIEW#<attempt>#<round>``. No GitHub
and no secret: this function holds none.

Outcomes, as ``Reviewed`` expects: ``pass``, ``blocking`` or
``needs_human``; ``paused`` when the kill switch is on (``Reviewed`` has
no ``paused`` branch, so the item stops ``needs_human``; see the
report's contract notes).

Idempotent: the stage only reads the stored raw output and rewrites its
own parsed fields.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Any

from changeworks.lambdas import common
from changeworks.stages import outcome
from changeworks.stages.review import review
from changeworks.state.table import TableLike


def run(
    event: dict[str, Any],
    *,
    table: TableLike,
    params: Any,
    now: Callable[[], datetime] = common.utc_now,
) -> dict[str, Any]:
    if common.killswitch(params).is_paused():
        return outcome("paused")
    return review(
        dict(event["item"]),
        int(event["round"]),
        int(event["attempt"]),
        table,
        None,
        now=now(),
    )


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    result = run(event, table=common.table(), params=common.params())
    common.log("review", **common.stage_keys(event), outcome=result)
    return common.plain(result)
