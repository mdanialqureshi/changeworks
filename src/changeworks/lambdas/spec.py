"""The ``Spec`` state: check, store and post the drafted spec.

DESIGN §2.2 step 4. Input: ``_keys("spec")`` (``drafts`` counts
re-drafts). :func:`changeworks.stages.spec.spec` runs with a
``drafter`` that returns the raw draft ``store`` kept for
``(execution, drafts)``; with none, the prompt and schema are stored and
the state answers ``think``.

Outcomes, as ``Specced`` expects: ``ok`` (with ``spec8`` and
``version``), ``think``, ``paused``, or ``failed`` (with ``reason``)
when the draft does not fit or is not a spec this factory runs, or the
item has no accepted triage. ``failed`` ends the item through the
state machine's ``Failed`` stop rather than as a Lambda error.

Idempotent: the stage posts the spec comment once it has a valid draft,
so the result is kept at ``RUN#<execution>`` / ``DRAFT#<drafts>`` and a
retried invocation returns it without posting again. (A crash between
the post and that write would post twice; Step Functions only retries
this task on Lambda service errors, which happen before the code runs.)
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Any

from changeworks.lambdas import common
from changeworks.stages import (
    GitHub,
    InvalidModelOutput,
    ItemRef,
    StageError,
    StagePaused,
    get_fields,
    outcome,
    update,
)
from changeworks.stages.spec import spec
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
    sk = common.think_sk("draft", event)
    decided = get_fields(table, ref.run, sk).get("decided")
    if isinstance(decided, dict) and decided.get("outcome"):
        return decided
    try:
        result = spec(
            dict(event["item"]),
            table,
            gh(),
            drafter=common.stored_model(table, ref.run, sk, now),
            killswitch=switch,
            now=now(),
        )
    except common.NeedModel:
        return outcome("think")
    except StagePaused:
        return outcome("paused")
    except InvalidModelOutput as exc:
        # why stays in the table for a person; the state gets the code
        result = outcome("failed", reason="invalid_draft")
        update(table, ref.run, sk, problem=str(exc)[:2000])
    except StageError as exc:
        result = outcome("failed", reason="no_accepted_triage")
        update(table, ref.run, sk, problem=str(exc)[:2000])
    update(table, ref.run, sk, decided=result)
    return result


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    secrets = common.secrets("spec")
    result = run(
        event,
        table=common.table(),
        gh=lambda: common.github(event["item"], secrets),
        params=common.params(),
    )
    common.log("spec", **common.stage_keys(event), outcome=result)
    return common.plain(result)
