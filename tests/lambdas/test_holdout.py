"""Holdout fetch: one payload per nonce, 403 for everything else."""

from __future__ import annotations

import base64
import json
from typing import Any

import pytest
from lambdakit import NONCE, params

from changeworks.jobs import ImplementPayload, ThinkPayload, VerifyPayload
from changeworks.lambdas import dispatch, holdout
from changeworks.stages import (
    LATEST,
    META,
    SPEC,
    approval_sk,
    attempt_sk,
    ready_pk,
)
from changeworks.state.table import Table, TableLike
from changeworks.untrusted import spec_hash
from tests.stages.stagekit import BASE, BUG_PATCH, EXECUTION, NOW, PK, RUN

SPEC_TEXT = "# Spec\n\nHandle a zero total.\n"
HASH = spec_hash(SPEC_TEXT)
CLOCK = 1_000_000.0
SCHEMA = json.dumps({"type": "object"})


def seed(
    table: TableLike, kind: str, task_class: str = "bug", **nonce: Any
) -> None:
    table.put(
        {
            "pk": PK,
            "sk": SPEC,
            "execution": EXECUTION,
            "text": SPEC_TEXT,
            "spec_hash": HASH,
            "draft": {"only_touch": ["src/quill/invoice.py"]},
        }
    )
    table.put(
        {"pk": PK, "sk": approval_sk("gate1"), "spec_hash": HASH, "login": "m"}
    )
    table.put(
        {"pk": PK, "sk": META, "execution": EXECUTION, "class": task_class}
    )
    table.put(
        {
            "pk": RUN,
            "sk": attempt_sk(1),
            "patch": BUG_PATCH,
            "spec_hash": HASH,
            "base_sha": BASE,
        }
    )
    table.put(
        {
            "pk": "HOLDOUT#501",
            "sk": "SET#LATEST",
            "tests": {"test_zero.py": "def test_zero():\n    assert True\n"},
            "ids": ["test_zero.py::test_zero"],
        }
    )
    table.put(
        {"pk": RUN, "sk": "TRIAGE#0", "prompt": "Triage.", "schema": SCHEMA}
    )
    fields = {
        "pk": f"HOLDOUT#{EXECUTION}",
        "sk": dispatch.nonce_sk(NONCE),
        "stage": kind,
        "execution": EXECUTION,
        "attempt": 1,
        "round": 0,
        "ttl": int(CLOCK) + 60,
        **nonce,
    }
    if kind == "think":
        fields.setdefault("think_sk", "TRIAGE#0")
    if kind == "verify":
        fields.setdefault("base_sha", BASE)
    table.put(fields)


def request(stage: str, nonce: str = NONCE, **extra: Any) -> dict[str, Any]:
    body = {"item": EXECUTION, "stage": stage, "nonce": nonce, **extra}
    return {
        "requestContext": {"http": {"method": "POST"}},
        "body": json.dumps(body),
    }


def call(table: TableLike, ev: dict[str, Any], p=None) -> tuple[int, Any]:
    reply = holdout.run(
        ev,
        table=table,
        params=p or params(),
        now=lambda: NOW,
        clock=lambda: CLOCK,
    )
    return reply["statusCode"], json.loads(reply["body"])


def test_implement_payload_once(any_table: TableLike) -> None:
    seed(any_table, "implement")
    status, body = call(any_table, request("implement"))
    assert status == 200
    payload = ImplementPayload.model_validate(body)
    assert payload.spec == SPEC_TEXT
    assert payload.spec_sha256 == HASH
    assert payload.task_class == "bug"
    status, body = call(any_table, request("implement"))
    assert (status, body) == (403, {"error": "forbidden"})


def test_implement_payload_carries_the_measured_runtime_signs(
    any_table: TableLike,
) -> None:
    # prepare takes signs 9-16 only from this payload; without them its
    # re-audit (and store) dropped a seeded L3 repo to L1.
    seed(any_table, "implement")
    any_table.put(
        {
            "pk": ready_pk(501),
            "sk": LATEST,
            "level": 3,
            "runtime_signs": {"9": True, "10": True, "12": False, "x": True},
        }
    )
    status, body = call(any_table, request("implement"))
    assert status == 200
    payload = ImplementPayload.model_validate(body)
    assert payload.runtime_signs == {9: True, 10: True, 12: False}


def test_implement_payload_with_no_readiness_record_has_no_signs(
    any_table: TableLike,
) -> None:
    seed(any_table, "implement")
    status, body = call(any_table, request("implement"))
    assert status == 200
    assert ImplementPayload.model_validate(body).runtime_signs == {}


def test_verify_payload_has_the_patch_holdouts_and_base(
    any_table: TableLike,
) -> None:
    seed(any_table, "verify", base_sha="d" * 40)
    status, body = call(any_table, request("verify"))
    assert status == 200
    payload = VerifyPayload.model_validate(body)
    assert payload.patch == BUG_PATCH
    assert payload.base_sha == "d" * 40
    assert payload.holdouts == {
        "test_zero.py": "def test_zero():\n    assert True\n"
    }
    assert payload.holdout_ids == ("test_zero.py::test_zero",)
    assert payload.flagged is None


def test_lint_types_verify_gets_the_flagged_files() -> None:
    table = Table()
    seed(table, "verify", task_class="lint-types")
    status, body = call(table, request("verify"))
    assert status == 200
    assert body["flagged"] == ["src/quill/invoice.py"]


def test_think_payload_is_prompt_and_schema_only() -> None:
    table = Table()
    seed(table, "think")
    status, body = call(table, request("think"))
    assert status == 200
    assert set(body) == {"item", "prompt", "schema"}
    payload = ThinkPayload.model_validate(body)
    assert payload.prompt == "Triage."


@pytest.mark.parametrize(
    ("change", "why"),
    [
        ({"stage": "implement"}, "another stage"),
        ({"ttl": int(CLOCK) - 1}, "expired"),
        ({"execution": "W-501-7-9"}, "another item"),
    ],
)
def test_a_mismatched_nonce_is_forbidden(change, why) -> None:
    table = Table()
    seed(table, "verify", **change)
    status, _ = call(table, request("verify"))
    assert status == 403, why


def test_unknown_nonce_unapproved_spec_and_missing_holdouts() -> None:
    table = Table()
    seed(table, "verify")
    assert call(table, request("verify", nonce="x" * 43))[0] == 403

    table = Table()
    seed(table, "implement")
    table.put({**table.get(PK, approval_sk("gate1")), "spec_hash": "0" * 64})
    assert call(table, request("implement"))[0] == 403

    table = Table()
    seed(table, "verify")
    table._items.pop(("HOLDOUT#501", "SET#LATEST"))
    assert call(table, request("verify"))[0] == 403

    table = Table()
    seed(table, "verify")
    table.put({**table.get(RUN, attempt_sk(1)), "spec_hash": "0" * 64})
    assert call(table, request("verify"))[0] == 403


def test_paused_is_forbidden_and_does_not_consume() -> None:
    table = Table()
    seed(table, "implement")
    assert call(table, request("implement"), p=params(pause="true"))[0] == 403
    assert call(table, request("implement"))[0] == 200


@pytest.mark.parametrize(
    "body",
    [
        "not json",
        json.dumps([1]),
        json.dumps({"item": EXECUTION, "stage": "implement"}),
        json.dumps({"item": "W-1", "stage": "implement", "nonce": NONCE}),
        json.dumps({"item": EXECUTION, "stage": "review", "nonce": NONCE}),
        json.dumps(
            {"item": EXECUTION, "stage": "implement", "nonce": "short"}
        ),
        json.dumps(
            {"item": EXECUTION, "stage": "implement", "nonce": NONCE, "x": 1}
        ),
        "x" * 5000,
    ],
)
def test_malformed_requests_are_400(body: str) -> None:
    status, _ = call(Table(), {"body": body})
    assert status == 400


def test_base64_bodies_and_methods() -> None:
    table = Table()
    seed(table, "implement")
    raw = json.dumps({"item": EXECUTION, "stage": "implement", "nonce": NONCE})
    ev = {
        "body": base64.b64encode(raw.encode()).decode(),
        "isBase64Encoded": True,
    }
    assert call(table, ev)[0] == 200
    get = {"requestContext": {"http": {"method": "GET"}}, "body": raw}
    assert call(table, get)[0] == 405
