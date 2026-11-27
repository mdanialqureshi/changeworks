"""Holdout fetch: serve a run its payload once, for its nonce (DESIGN §2.1).

A Lambda function URL (reserved concurrency 2), the only function that
reads ``HOLDOUT#``. A job POSTs ``{"item", "stage", "nonce"}``
(:func:`changeworks.jobs.fetch_payload`); the answer is one of

- ``implement``: :class:`~changeworks.jobs.ImplementPayload` (the
  approved spec, its hash, the task class);
- ``verify``: :class:`~changeworks.jobs.VerifyPayload` (the spec, the
  attempt's patch, the base SHA dispatch recorded, the holdout tests and
  their IDs, and for ``lint-types`` the flagged files);
- ``think``: :class:`~changeworks.jobs.ThinkPayload` (the prompt and the
  JSON schema the stage stored, nothing else);

or ``400`` (not a well-formed request) or ``403`` (anything else: an
unknown, expired, used or mismatched nonce; no approved spec; no holdout
set). A ``403`` says no more than that, so the function is no oracle.

Rules decided here (the design is silent):

- **Consumed once.** ``HOLDOUT#<execution>`` / ``USED#<sha256(nonce)>``
  is written if absent before anything is served; a second request with
  the same nonce is ``403``. The nonce itself is never stored.
- **Only the approved spec is served**: ``SPEC`` must belong to the
  execution and its hash must equal ``APPROVAL#gate1``'s.
- **The holdout set** is ``HOLDOUT#<repoId>`` / ``SET#<base_sha>``, else
  ``SET#LATEST``; its fields are ``tests`` (``{path: text}``) and
  ``ids`` (pytest IDs). No set is ``403``: verify never runs without
  holdouts.
- **Flagged files** (``lint-types`` only) are the spec's ``only_touch``
  list: the files the issue named and the spec approved.
"""

from __future__ import annotations

import base64
import json
import re
import time
from collections.abc import Callable, Mapping
from datetime import datetime
from typing import Any

from pydantic import ValidationError

from changeworks.contract import TaskClass
from changeworks.jobs import (
    ITEM_RE,
    NONCE_RE,
    ImplementPayload,
    ThinkPayload,
    VerifyPayload,
)
from changeworks.lambdas import common
from changeworks.stages import (
    LATEST,
    META,
    SPEC,
    ItemRef,
    approval_sk,
    attempt_sk,
    get_fields,
    iso,
    ready_pk,
    runtime_signs,
)
from changeworks.state.table import IF_ABSENT, ConditionFailed, TableLike

STAGES = ("implement", "verify", "think")
MAX_BODY = 4096
_ITEM = re.compile(r"W-([0-9]+)-([0-9]+)-([0-9]+)")


class Refused(Exception):
    """Answer 403; ``why`` goes to the log only."""

    def __init__(self, why: str) -> None:
        super().__init__(why)
        self.why = why


def respond(status: int, body: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "statusCode": status,
        "headers": {
            "content-type": "application/json",
            "cache-control": "no-store",
        },
        "body": json.dumps(body, separators=(",", ":"), sort_keys=True),
    }


def run(
    event: Mapping[str, Any],
    *,
    table: TableLike,
    params: Any,
    now: Callable[[], datetime] = common.utc_now,
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    method = (event.get("requestContext") or {}).get("http", {}).get("method")
    if method not in (None, "POST"):
        return respond(405, {"error": "POST only"})
    request = _request(event)
    if request is None:
        return respond(400, {"error": "bad request"})
    item, stage, nonce = request
    try:
        if common.killswitch(params).is_paused():
            raise Refused("paused")
        payload = _serve(table, item, stage, nonce, now, clock)
    except Refused as refused:
        common.log("holdout_refused", item=item, stage=stage, why=refused.why)
        return respond(403, {"error": "forbidden"})
    common.log("holdout_served", item=item, stage=stage)
    return respond(200, payload)


def _request(event: Mapping[str, Any]) -> tuple[str, str, str] | None:
    raw = event.get("body") or ""
    try:
        if event.get("isBase64Encoded"):
            raw = base64.b64decode(raw).decode("utf-8")
        if len(raw) > MAX_BODY:
            return None
        data = json.loads(raw)
    except ValueError, UnicodeDecodeError:
        return None
    if not isinstance(data, dict) or set(data) != {"item", "stage", "nonce"}:
        return None
    item, stage, nonce = data["item"], data["stage"], data["nonce"]
    if not all(isinstance(v, str) for v in (item, stage, nonce)):
        return None
    if not ITEM_RE.fullmatch(item) or stage not in STAGES:
        return None
    if not NONCE_RE.fullmatch(nonce):
        return None
    return item, stage, nonce


def _serve(
    table: TableLike,
    item: str,
    stage: str,
    nonce: str,
    now: Callable[[], datetime],
    clock: Callable[[], float],
) -> dict[str, Any]:
    pk = f"HOLDOUT#{item}"
    digest = common.sha256(nonce)
    held = get_fields(table, pk, f"NONCE#{digest}")
    if not held:
        raise Refused("unknown nonce")
    if held.get("stage") != stage or held.get("execution") != item:
        raise Refused("nonce is for another stage or item")
    ttl = held.get("ttl")
    if ttl is None or int(ttl) < int(clock()):
        raise Refused("nonce expired")
    try:
        table.put(
            {"pk": pk, "sk": f"USED#{digest}", "at": iso(now())},
            condition=IF_ABSENT,
        )
    except ConditionFailed:
        raise Refused("nonce used") from None
    match = _ITEM.fullmatch(item)
    assert match is not None
    ref = ItemRef.from_event(
        {"repo_id": int(match[1]), "issue": int(match[2]), "execution": item}
    )
    try:
        if stage == "think":
            return _think(table, ref, held)
        spec = _approved_spec(table, ref)
        if stage == "implement":
            return ImplementPayload(
                item=item,
                task_class=spec["class"],
                spec=spec["text"],
                spec_sha256=spec["spec_hash"],
                runtime_signs=_runtime_signs(table, ref),
            ).model_dump(mode="json")
        return _verify(table, ref, held, spec)
    except (ValidationError, KeyError, TypeError, ValueError) as exc:
        raise Refused(f"payload does not fit: {type(exc).__name__}") from None


def _runtime_signs(table: TableLike, ref: ItemRef) -> dict[int, bool]:
    """The last measured signs 9-16, so prepare's re-audit keeps them.

    ``prepare`` reads signs 1-8 from the files and takes 9-16 only from
    the payload. Without them every implement run audits the repo as if
    nobody had measured anything, and ``store`` writes that lower level
    over the seeded one (a live run dropped the demo from L3 to L1).
    """
    return runtime_signs(
        get_fields(table, ready_pk(ref.repo_id), LATEST).get("runtime_signs")
    )


def _approved_spec(table: TableLike, ref: ItemRef) -> dict[str, Any]:
    spec = get_fields(table, ref.pk, SPEC)
    approval = get_fields(table, ref.pk, approval_sk("gate1"))
    meta = get_fields(table, ref.pk, META)
    if spec.get("execution") != ref.execution or not spec.get("spec_hash"):
        raise Refused("no spec for this execution")
    if approval.get("spec_hash") != spec["spec_hash"]:
        raise Refused("spec not approved")
    if meta.get("execution") != ref.execution or not meta.get("class"):
        raise Refused("no task class for this execution")
    return {**spec, "class": meta["class"]}


def _think(
    table: TableLike, ref: ItemRef, held: Mapping[str, Any]
) -> dict[str, Any]:
    sk = held.get("think_sk")
    if not isinstance(sk, str):
        raise Refused("nonce names no think record")
    asked = get_fields(table, ref.run, sk)
    payload = ThinkPayload.model_validate(
        {
            "item": ref.execution,
            "prompt": asked.get("prompt"),
            "schema": asked.get("schema"),
        }
    )
    return payload.model_dump(mode="json", by_alias=True)


def _verify(
    table: TableLike,
    ref: ItemRef,
    held: Mapping[str, Any],
    spec: Mapping[str, Any],
) -> dict[str, Any]:
    attempt = int(held["attempt"])
    run = get_fields(table, ref.run, attempt_sk(attempt))
    if run.get("spec_hash") != spec["spec_hash"]:
        raise Refused("attempt was not built from the approved spec")
    base = str(held.get("base_sha") or run.get("base_sha") or "")
    holdouts = get_fields(table, f"HOLDOUT#{ref.repo_id}", f"SET#{base}")
    if not holdouts:
        holdouts = get_fields(table, f"HOLDOUT#{ref.repo_id}", "SET#LATEST")
    tests = holdouts.get("tests")
    if not isinstance(tests, Mapping) or not tests:
        raise Refused("no holdout set")
    flagged = None
    if TaskClass(spec["class"]) is TaskClass.LINT_TYPES:
        flagged = tuple(str(p) for p in spec["draft"]["only_touch"])
    payload = VerifyPayload(
        item=ref.execution,
        task_class=spec["class"],
        spec=spec["text"],
        spec_sha256=spec["spec_hash"],
        base_sha=base,
        patch=run["patch"],
        holdouts={str(k): str(v) for k, v in tests.items()},
        holdout_ids=tuple(str(i) for i in holdouts.get("ids") or ()),
        flagged=flagged,
    )
    return payload.model_dump(mode="json")


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    return run(event, table=common.table(), params=common.params())
