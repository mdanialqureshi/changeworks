"""The ``Intake`` state: rules, policy, then triage on stored output.

DESIGN §2.2 step 2. Input (``pipeline/asl.py`` ``_keys("intake")``):
``stage``, ``item``, ``round``, ``attempt``, ``asked``, ``drafts``.

The model never runs here. :func:`run` calls
:func:`changeworks.stages.intake.intake` with a ``triager`` that returns
the raw output ``store`` kept for ``(execution, asked)``; with none, it
stores the prompt and schema and the state answers ``think``, so the
state machine starts a think run and comes back.

Outcomes: ``accept``, ``needs_info``, ``reject`` (with ``refusal``),
``paused`` or ``think``.

Idempotent: the decision is kept at ``RUN#<execution>`` /
``TRIAGE#<asked>`` and a retried invocation returns it unchanged
(intake's own re-entry rule would otherwise read a retry after
``needs_info`` as the second round). Intake writes nothing before the
model call but this execution's fresh ``META``, and posts nothing.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Any

from changeworks.lambdas import common
from changeworks.stages import GitHub, ItemRef, get_fields, outcome, update
from changeworks.stages.intake import intake
from changeworks.state.table import TableLike


def run(
    event: dict[str, Any],
    *,
    table: TableLike,
    gh: Callable[[], GitHub],
    params: Any,
    now: Callable[[], datetime] = common.utc_now,
) -> dict[str, Any]:
    ref = ItemRef.from_event(event["item"])
    switch = common.killswitch(params)
    if switch.is_paused():
        return outcome("paused")
    sk = common.think_sk("triage", event)
    decided = get_fields(table, ref.run, sk).get("decided")
    if isinstance(decided, dict) and decided.get("outcome"):
        return decided
    try:
        result = intake(
            dict(event["item"]),
            table,
            gh(),
            triager=common.stored_model(table, ref.run, sk, now),
            killswitch=switch,
            now=now(),
        )
    except common.NeedModel:
        return outcome("think")
    if result.get("outcome") != "paused":
        update(table, ref.run, sk, decided=result)
    return result


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    secrets = common.secrets("intake")
    result = run(
        event,
        table=common.table(),
        gh=lambda: common.github(event["item"], secrets),
        params=common.params(),
    )
    common.log("intake", **common.stage_keys(event), outcome=result)
    return common.plain(result)
