"""The ``Publish`` state: push the verified patch, tree check, draft PR.

DESIGN §2.2 step 9. Input: ``_keys("publish")``. Runs
:func:`changeworks.stages.publish.publish`. Outcomes, as ``Published``
expects: ``ok`` (with ``pr``), else ``needs_human`` (with ``reason``);
``paused`` when the kill switch is on (``Published`` has no ``paused``
branch: the item stops ``needs_human``).

Idempotent: ``RUN#<execution>`` / ``PUBLISH#<attempt>#<round>`` that
says ``ok`` for the same verify run (``verify_run``) answers ``ok``
again without pushing, opening a PR or posting a check run twice. A
re-verify with the same counters (Gate 2's ``new_push``) has a new
verify run, so it publishes again.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Any

from changeworks.lambdas import common
from changeworks.stages import (
    GitHub,
    ItemRef,
    get_fields,
    outcome,
    publish_sk,
    update,
    verify_sk,
)
from changeworks.stages.publish import publish
from changeworks.state.table import TableLike


def run(
    event: dict[str, Any],
    *,
    table: TableLike,
    gh: Callable[[], GitHub],
    params: Any,
    now: Callable[[], datetime] = common.utc_now,
) -> dict[str, Any]:
    if common.killswitch(params).is_paused():
        return outcome("paused")
    ref = ItemRef.from_event(event["item"])
    attempt, round_ = int(event["attempt"]), int(event["round"])
    sk = publish_sk(attempt, round_)
    verify_run = get_fields(table, ref.run, verify_sk(attempt, round_)).get(
        "run_id"
    )
    done = get_fields(table, ref.run, sk)
    if (
        done.get("outcome") == "ok"
        and done.get("pr")
        and done.get("verify_run") == verify_run
    ):
        return outcome("ok", pr=done["pr"])
    result = publish(
        dict(event["item"]), round_, attempt, table, gh(), now=now()
    )
    update(table, ref.run, sk, verify_run=verify_run)
    return result


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    secrets = common.secrets("publish")
    result = run(
        event,
        table=common.table(),
        gh=lambda: common.github(event["item"], secrets),
        params=common.params(),
    )
    common.log("publish", **common.stage_keys(event), outcome=result)
    return common.plain(result)
