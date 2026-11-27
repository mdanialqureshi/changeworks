"""Store: write a run's callback to ``RUN#`` and answer with keys only.

DESIGN §2.1 MN-1, §2.2 steps 6-7. Input: ``_keys(stage)`` plus
``callback`` (the run's ``SendTaskSuccess`` output, ``$.last``). The
callback is in the state for this one transition; this Lambda writes it
to the table and its answer carries no patch, evidence or raw output.

| stage              | callback model        | writes                                   | outcomes |
|--------------------|-----------------------|------------------------------------------|----------|
| triage, draft      | ``ThinkCallback``     | ``TRIAGE#<asked>`` / ``DRAFT#<drafts>`` ``raw`` | ``ok`` |
| implement          | ``ImplementCallback`` | ``ATTEMPT#<attempt>``; ``READY#<repo>``  | ``ok``, ``throttled`` (+ ``wait_seconds``), ``budget_exceeded``, ``monthly_budget``, ``spec_mismatch`` |
| verify             | ``VerifyCallback``    | ``VERIFY#<attempt>#<round>``, ``REVIEW#<attempt>#<round>`` ``raw`` | ``pass``, ``fail``, ``refused`` |

A callback that does not fit its model, or names another item, is
:class:`CallbackRejected`: the Lambda fails and the state machine ends
the item ``failed``. The error names field paths and error types only;
it never quotes the payload (the message lands in the execution
history).

Rules decided here (the design is silent):

- ``{"outcome": "paused"}`` is what dispatch sends when the kill switch
  was on; it passes through as ``paused``. An implement result that
  arrives while paused is stored, and the answer is ``paused``
  (every choice after a run has a ``paused`` branch; the think stages
  pass straight back to their stage, which checks the switch first).
- **Provider errors.** When Claude Code stopped on a plan, rate or
  spend limit, ``report`` sends ``provider_stop`` and no patch, and that
  stop is the outcome. A callback with a patch whose ``is_error`` is
  true is mapped the same way with
  :func:`~changeworks.errors.map_provider_error`; any other error keeps
  ``ok`` (a patch exists and verify judges it).
- ``wait_seconds`` is the time to the reset the error names (or
  ``DEFAULT_WAIT_S`` when none does), plus 30-120 s of jitter, at least
  ``MIN_WAIT_S`` and at most ``MAX_WAIT_S``.
- **ATTEMPT#** carries what publish and record read: ``patch``,
  ``spec_hash``, ``base_sha``, ``usage``, ``engine`` (the callback's:
  ``claude-code`` or ``scripted``), ``model``, ``provider``,
  ``billing_mode`` (from the reservation's route), ``paid_usd`` (0 on
  plan, and 0 for a ``scripted`` run on any route: no model was called)
  and ``list_usd`` (from ``models.prices``, the dated price table, when
  set; else absent; a scripted run's usage is zero, so it is 0).
- **Engine everywhere**: ``TRIAGE#``/``DRAFT#`` and ``REVIEW#`` rows
  keep the callback's ``engine`` too (``api`` for dispatch's own think
  call), so ``history`` can tell a scripted run from a live one by any
  model step, not only implement.
- **VERIFY#** carries what publish reads: ``outcome`` (the decision),
  ``tree``, ``base_sha``, ``checks`` (``[{name, ok}]``), ``holdouts``
  (``{passed, total}``), ``tests`` (``{before, after}``), plus the
  evidence itself.
- **Readiness**: the implement run's readiness record is written to
  ``READY#<repoId>`` at its base SHA and ``LATEST``.
- **Idempotent**: a retried store with the same ``run_id`` and the same
  content returns the outcome it stored; writes are plain puts.
"""

from __future__ import annotations

import json
import random
from collections.abc import Callable, Mapping
from datetime import datetime
from decimal import Decimal
from typing import Any

from pydantic import ValidationError

from changeworks.contract import allowed_classes, readiness_level
from changeworks.errors import map_provider_error, reset_at
from changeworks.jobs.report import (
    CALLBACKS,
    ImplementCallback,
    ThinkCallback,
    VerifyCallback,
)
from changeworks.lambdas import common
from changeworks.stages import (
    LATEST,
    RESERVATION,
    SPEC,
    ItemRef,
    attempt_sk,
    get_fields,
    iso,
    outcome,
    ready_pk,
    replace,
    review_sk,
    runtime_signs,
    update,
    verify_sk,
)
from changeworks.state.ledger import Route
from changeworks.state.runs import Usage, billing_mode_for, list_usd
from changeworks.state.table import TableLike

KINDS = {
    "triage": "think",
    "draft": "think",
    "implement": "implement",
    "verify": "verify",
}
DEFAULT_WAIT_S = 3600
MIN_WAIT_S = 60
MAX_WAIT_S = 24 * 3600
JITTER_S = (30, 120)
PROVIDER_STOPS = frozenset({"throttled", "budget_exceeded", "monthly_budget"})


class CallbackRejected(ValueError):
    """The callback is not a valid result for this stage and item."""


def run(
    event: dict[str, Any],
    *,
    table: TableLike,
    params: Any,
    now: Callable[[], datetime] = common.utc_now,
    jitter: Callable[[int, int], int] = random.randint,
    metric: Callable[..., Any] = common.emit,
) -> dict[str, Any]:
    stage = event["stage"]
    if stage not in KINDS:
        raise ValueError(f"store does not take {stage!r}")
    ref = ItemRef.from_event(event["item"])
    callback = event.get("callback")
    if callback == {"outcome": "paused"}:
        return outcome("paused")
    parsed = validate(KINDS[stage], callback)
    if parsed.item != ref.execution:
        raise CallbackRejected(f"{stage}: the callback names another item")
    when = now()
    if isinstance(parsed, ThinkCallback):
        return _think(event, stage, ref, parsed, table, when)
    if isinstance(parsed, ImplementCallback):
        result = _implement(
            event, ref, parsed, table, params, when, jitter, metric
        )
        # the result is kept either way; a pause stops the item here
        if common.killswitch(params).is_paused():
            return outcome("paused")
        return result
    assert isinstance(parsed, VerifyCallback)
    return _verify(event, ref, parsed, table, when, metric)


def validate(
    kind: str, callback: Any
) -> ThinkCallback | ImplementCallback | VerifyCallback:
    """The typed callback, or CallbackRejected naming fields only."""
    if not isinstance(callback, Mapping):
        raise CallbackRejected(f"{kind}: the callback is not an object")
    if callback.get("stage") != kind:
        raise CallbackRejected(f"{kind}: the callback is for another stage")
    try:
        return CALLBACKS[kind].model_validate(dict(callback))  # type: ignore[return-value]
    except ValidationError as exc:
        where = sorted(
            {
                ".".join(str(p) for p in err["loc"]) + f" ({err['type']})"
                for err in exc.errors(include_input=False, include_url=False)
            }
        )
        raise CallbackRejected(
            f"{kind}: invalid callback at " + ", ".join(where[:10])
        ) from None


# --- think ---------------------------------------------------------------------


def _think(
    event: Mapping[str, Any],
    stage: str,
    ref: ItemRef,
    parsed: ThinkCallback,
    table: TableLike,
    when: datetime,
) -> dict[str, Any]:
    sk = common.think_sk(stage, event)
    asked = get_fields(table, ref.run, sk)
    if not asked.get("prompt"):
        raise CallbackRejected(f"{stage}: nothing was asked at {sk}")
    update(
        table,
        ref.run,
        sk,
        raw=parsed.record.raw,
        raw_sha256=common.sha256(parsed.record.raw),
        think=common.dynamo_safe(parsed.record.claude),
        think_run=parsed.run_id,
        engine=parsed.engine,
        stored_at=iso(when),
    )
    return outcome("ok")


# --- implement -----------------------------------------------------------------


def _implement(
    event: Mapping[str, Any],
    ref: ItemRef,
    parsed: ImplementCallback,
    table: TableLike,
    params: Any,
    when: datetime,
    jitter: Callable[[int, int], int],
    metric: Callable[..., Any],
) -> dict[str, Any]:
    attempt = int(event["attempt"])
    sk = attempt_sk(attempt)
    record = parsed.record
    held = get_fields(table, ref.run, sk)
    if (
        held.get("run_id") == parsed.run_id
        and held.get("patch_sha256") == record.patch_sha256
        and isinstance(held.get("decided"), dict)
    ):
        return dict(held["decided"])

    claude = dict(record.claude or {})
    reservation = get_fields(table, ref.run, RESERVATION)
    route = Route(str(reservation.get("route") or Route.PLAN.value))
    usage = _usage(claude.get("usage"))
    models = params.models()
    model = _model_name(claude) or str(models.get("default") or "unknown")
    listed = _list_usd(usage, models.get("prices"), model)
    paid = Decimal(0)
    if route is Route.API and listed is not None and not _scripted(parsed):
        paid = listed

    result = outcome("ok")
    spec = get_fields(table, ref.pk, SPEC)
    if spec.get("execution") != ref.execution or spec.get("spec_hash") != (
        parsed.spec_sha256
    ):
        result = outcome("spec_mismatch")
    elif parsed.provider_stop is not None:
        result = outcome(parsed.provider_stop)
        if parsed.provider_stop == "throttled":
            result["wait_seconds"] = _wait(
                claude.get("error_result"), when, jitter
            )
    elif claude.get("is_error"):
        stop = map_provider_error(
            int(claude.get("api_error_status") or 0),
            str(claude.get("error_result") or ""),
        )
        if stop in PROVIDER_STOPS:
            result = outcome(stop)
        if stop == "throttled":
            result["wait_seconds"] = _wait(
                claude.get("error_result"), when, jitter
            )

    replace(
        table,
        ref.run,
        sk,
        execution=ref.execution,
        attempt=attempt,
        round=event.get("round"),
        run_id=parsed.run_id,
        run_attempt=parsed.run_attempt,
        **{
            key: value
            for key, value in (
                ("patch", record.patch),
                ("patch_bytes", record.patch_bytes),
                ("patch_sha256", record.patch_sha256),
            )
            if value is not None
        },
        spec_hash=parsed.spec_sha256,
        base_sha=parsed.base_sha,
        engine=parsed.engine,
        provider="anthropic",
        model=model,
        billing_mode=billing_mode_for(route),
        usage=usage.model_dump(),
        paid_usd=paid,
        list_usd=listed,
        claude=common.dynamo_safe(claude),
        outcome=result["outcome"],
        decided=result,
        stored_at=iso(when),
    )
    _readiness(table, ref, parsed, when)

    values: dict[str, Any] = {"OutputTokens": usage.output_tokens}
    prompt = (
        usage.input_tokens + usage.cache_read_tokens + usage.cache_write_tokens
    )
    if prompt:
        values["CacheReadRatio"] = usage.cache_read_tokens / prompt
    if listed is not None:
        values["ListCostUsd"] = listed
    duration = claude.get("duration_ms")
    if isinstance(duration, (int, float)) and not isinstance(duration, bool):
        values["JobMinutes"] = duration / 60000
    if result["outcome"] == "throttled":
        values["Throttled"] = 1
    metric(values)
    return result


def _scripted(parsed: ImplementCallback) -> bool:
    """A scripted run called no model: it is never paid."""
    return parsed.engine == "scripted"


def _usage(raw: Any) -> Usage:
    """Claude Code's ``usage`` block as a :class:`Usage` (0 if absent)."""
    raw = raw if isinstance(raw, Mapping) else {}

    def count(*names: str) -> int:
        for name in names:
            value = raw.get(name)
            if isinstance(value, int) and not isinstance(value, bool):
                return max(value, 0)
        return 0

    return Usage(
        input_tokens=count("input_tokens"),
        output_tokens=count("output_tokens"),
        cache_read_tokens=count(
            "cache_read_input_tokens", "cache_read_tokens"
        ),
        cache_write_tokens=count(
            "cache_creation_input_tokens", "cache_write_tokens"
        ),
    )


def _model_name(claude: Mapping[str, Any]) -> str | None:
    """The model that did most of the output, from ``modelUsage``."""
    per_model = claude.get("modelUsage")
    if not isinstance(per_model, Mapping) or not per_model:
        return None

    def output(name: str) -> int:
        value = per_model.get(name)
        if isinstance(value, Mapping):
            tokens = value.get("outputTokens", 0)
            return tokens if isinstance(tokens, int) else 0
        return 0

    return str(max(sorted(per_model), key=output))


def _list_usd(usage: Usage, prices: Any, model: str) -> Decimal | None:
    if not isinstance(prices, Mapping):
        return None
    try:
        return list_usd(usage, prices, model)
    except KeyError, TypeError, ValueError:
        return None


def _wait(text: Any, when: datetime, jitter: Callable[[int, int], int]) -> int:
    found = reset_at(None, str(text or ""), now=when)
    seconds = DEFAULT_WAIT_S
    if found is not None:
        seconds = int((found - when).total_seconds())
    seconds += jitter(*JITTER_S)
    return max(MIN_WAIT_S, min(MAX_WAIT_S, seconds))


def _readiness(
    table: TableLike, ref: ItemRef, parsed: ImplementCallback, when: datetime
) -> None:
    ready = parsed.record.readiness
    if not isinstance(ready, Mapping):
        return
    level = ready.get("level")
    if isinstance(level, bool) or not isinstance(level, int):
        return
    unlocks = [str(c) for c in ready.get("unlocks") or []]
    measured = runtime_signs(ready.get("runtime_signs"))
    if not measured:
        # An audit without signs 9-16 (a job from before they were
        # passed, or a lost payload) would lower the level only because
        # nobody re-measured them: carry the last measured ones forward
        # and recompute the level from those and this audit's files.
        previous = get_fields(table, ready_pk(ref.repo_id), LATEST)
        measured = runtime_signs(previous.get("runtime_signs"))
        files = _file_signs(ready.get("signs"))
        if measured and files is not None:
            level = int(readiness_level(files | measured))
            unlocks = sorted(str(c) for c in allowed_classes(level))
    fields = {
        "level": level,
        "unlocks": unlocks,
        "signs": common.dynamo_safe(ready.get("signs") or []),
        "runtime_signs": {str(n): ok for n, ok in measured.items()},
        "sha": parsed.base_sha,
        "execution": ref.execution,
        "at": iso(when),
    }
    replace(table, ready_pk(ref.repo_id), parsed.base_sha, **fields)
    replace(table, ready_pk(ref.repo_id), LATEST, **fields)


def _file_signs(value: Any) -> dict[int, bool] | None:
    """Signs 1-8 from an audit's ``signs`` list; None if it is malformed."""
    if not isinstance(value, list):
        return None
    found: dict[int, bool] = {}
    for sign in value:
        if not isinstance(sign, Mapping):
            return None
        number, ok = sign.get("number"), sign.get("ok")
        if isinstance(number, bool) or not isinstance(number, int):
            return None
        if not 1 <= number <= 8 or not isinstance(ok, bool):
            return None
        found[number] = ok
    return found


# --- verify ----------------------------------------------------------------------


def _verify(
    event: Mapping[str, Any],
    ref: ItemRef,
    parsed: VerifyCallback,
    table: TableLike,
    when: datetime,
    metric: Callable[..., Any],
) -> dict[str, Any]:
    attempt, round_ = int(event["attempt"]), int(event["round"])
    spec = get_fields(table, ref.pk, SPEC)
    if spec.get("spec_hash") != parsed.spec_sha256:
        raise CallbackRejected("verify: the spec hash is not the approved one")
    evidence = parsed.record.evidence
    holdouts = evidence.get("holdouts")
    holdouts = holdouts if isinstance(holdouts, Mapping) else {}
    checks = []
    for name in ("checks", "bug_repro_head"):
        ran = evidence.get(name)
        if isinstance(ran, Mapping) and "exit_code" in ran:
            checks.append({"name": name, "ok": ran.get("exit_code") == 0})
    policy = evidence.get("policy")
    policy = policy if isinstance(policy, Mapping) else {}
    replace(
        table,
        ref.run,
        verify_sk(attempt, round_),
        execution=ref.execution,
        attempt=attempt,
        round=round_,
        run_id=parsed.run_id,
        run_attempt=parsed.run_attempt,
        outcome=parsed.decision,
        spec_hash=parsed.spec_sha256,
        tree=parsed.tree,
        base_sha=parsed.base_sha or None,
        checks=checks,
        holdouts={
            "passed": len(holdouts.get("passed") or []),
            "total": len(holdouts.get("required") or []),
        },
        tests={
            "before": evidence.get("collected_before"),
            "after": evidence.get("collected_after"),
        },
        reasons=[str(r)[:500] for r in evidence.get("reasons") or []][:20],
        refusal=policy.get("refusal"),
        evidence=common.dynamo_safe(evidence),
        stored_at=iso(when),
    )
    review = parsed.record.review
    if isinstance(review, Mapping) and "structured_output" in review:
        meta = {k: v for k, v in review.items() if k != "structured_output"}
        replace(
            table,
            ref.run,
            review_sk(attempt, round_),
            execution=ref.execution,
            raw=json.dumps(
                review["structured_output"],
                separators=(",", ":"),
                sort_keys=True,
            ),
            review=common.dynamo_safe(meta),
            run_id=parsed.run_id,
            engine=parsed.engine,
            stored_at=iso(when),
        )
    if parsed.decision != "pass":
        metric({"VerifyFailures": 1})
    return outcome(parsed.decision)


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    result = run(event, table=common.table(), params=common.params())
    common.log("store", **common.stage_keys(event), outcome=result)
    return common.plain(result)
