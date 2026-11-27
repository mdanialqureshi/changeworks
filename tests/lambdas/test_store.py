"""Store: validate the callback, write RUN#, answer with keys only."""

from __future__ import annotations

import hashlib
import json
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from lambdakit import params

from changeworks.lambdas import store
from changeworks.lambdas.store import CallbackRejected
from changeworks.stages import (
    LATEST,
    RESERVATION,
    SPEC,
    attempt_sk,
    ready_pk,
    review_sk,
    verify_sk,
)
from changeworks.state.table import Table, TableLike
from tests.stages.stagekit import (
    BASE,
    BUG_PATCH,
    EXECUTION,
    ITEM,
    NOW,
    PK,
    REPO_ID,
    RUN,
    SPEC_HASH,
    TREE,
)

PRICES = {
    "as_of": "2026-11-01",
    "models": {
        "claude-haiku-5-5": {
            "input": "1",
            "output": "5",
            "cache_read": "0.1",
            "cache_write": "1.25",
        }
    },
}


def event(stage: str, callback: Any, **extra: Any) -> dict[str, Any]:
    return {
        "stage": stage,
        "item": dict(ITEM, installation=99),
        "round": 0,
        "attempt": 1,
        "asked": 0,
        "drafts": 0,
        "callback": callback,
        **extra,
    }


def base(stage: str) -> dict[str, Any]:
    return {
        "schema": "changeworks.report/1",
        "stage": stage,
        "item": EXECUTION,
        "run_id": "777",
        "run_attempt": "1",
    }


def implement_cb(**claude: Any) -> dict[str, Any]:
    data = BUG_PATCH.encode()
    meta = {
        "is_error": False,
        "num_turns": 12,
        "duration_ms": 90_000,
        "usage": {
            "input_tokens": 1000,
            "output_tokens": 500,
            "cache_read_input_tokens": 9000,
            "cache_creation_input_tokens": 0,
        },
        "modelUsage": {"claude-haiku-5-5": {"outputTokens": 500}},
        **claude,
    }
    return {
        **base("implement"),
        "spec_sha256": SPEC_HASH,
        "base_sha": BASE,
        "record": {
            "patch": BUG_PATCH,
            "patch_bytes": len(data),
            "patch_sha256": hashlib.sha256(data).hexdigest(),
            "claude": meta,
            "readiness": {"level": 3, "unlocks": ["bug"], "signs": []},
        },
    }


def verify_cb(decision: str = "pass", **extra: Any) -> dict[str, Any]:
    evidence = {
        "decision": decision,
        "policy": {"base_sha": BASE, "tree": TREE, "refusal": None},
        "reasons": [] if decision == "pass" else ["holdout failed"],
        "collected_before": 120,
        "collected_after": 121,
        "checks": {"exit_code": 0, "tail": "ok"},
        "holdouts": {
            "required": ["a", "b", "c"],
            "passed": ["a", "b", "c"] if decision == "pass" else ["a"],
            "missing_or_failed": [],
        },
    }
    review = None
    if decision == "pass":
        review = {
            "is_error": False,
            "structured_output": {"findings": [], "summary": "fine"},
        }
    return {
        **base("verify"),
        "spec_sha256": SPEC_HASH,
        "base_sha": BASE,
        "tree": TREE,
        "decision": decision,
        "record": {"evidence": evidence, "review": review},
        **extra,
    }


def seed_spec(table: TableLike) -> None:
    table.put(
        {"pk": PK, "sk": SPEC, "execution": EXECUTION, "spec_hash": SPEC_HASH}
    )


def run(table, ev, p=None, seen=None):
    return store.run(
        ev,
        table=table,
        params=p or params(models={"default": "claude-haiku-5-5"}),
        now=lambda: NOW,
        jitter=lambda lo, hi: 45,
        metric=(seen.append if seen is not None else lambda v: None),
    )


def no_payload(result: dict[str, Any]) -> None:
    text = json.dumps(result).lower()
    for word in ("patch", "body", "report", "evidence", "holdout", "diff"):
        assert word not in text


# --- think -------------------------------------------------------------------------


def test_think_output_is_stored_where_the_stage_asked(
    any_table: TableLike,
) -> None:
    any_table.put({"pk": RUN, "sk": "TRIAGE#0", "prompt": "p", "schema": "{}"})
    callback = {
        **base("think"),
        "record": {"raw": '{"verdict":"accept"}', "claude": {"num_turns": 1}},
    }
    result = run(any_table, event("triage", callback))
    assert result == {"outcome": "ok"}
    stored = any_table.get(RUN, "TRIAGE#0")
    assert stored["raw"] == '{"verdict":"accept"}'
    assert stored["prompt"] == "p"
    assert stored["think_run"] == "777"


def test_think_output_with_nothing_asked_is_rejected() -> None:
    callback = {**base("think"), "record": {"raw": "{}"}}
    with pytest.raises(CallbackRejected, match="nothing was asked"):
        run(Table(), event("draft", callback))


def test_a_callback_for_another_item_or_stage_is_rejected() -> None:
    table = Table()
    table.put({"pk": RUN, "sk": "DRAFT#0", "prompt": "p"})
    other = {**base("think"), "item": "W-501-7-2", "record": {"raw": "{}"}}
    with pytest.raises(CallbackRejected, match="another item"):
        run(table, event("draft", other))
    with pytest.raises(CallbackRejected, match="another stage"):
        run(table, event("draft", implement_cb()))
    with pytest.raises(CallbackRejected, match="not an object"):
        run(table, event("draft", "a string"))


def test_rejections_never_quote_the_payload() -> None:
    callback = implement_cb()
    callback["record"]["patch"] = "SECRET-PATCH-TEXT"
    callback["base_sha"] = "SECRET-BASE"
    with pytest.raises(CallbackRejected) as caught:
        run(Table(), event("implement", callback))
    message = str(caught.value)
    assert "SECRET" not in message
    assert "record" in message


def test_paused_from_dispatch_passes_through() -> None:
    result = run(Table(), event("implement", {"outcome": "paused"}))
    assert result == {"outcome": "paused"}


# --- implement ---------------------------------------------------------------------


def test_implement_writes_the_attempt_and_readiness(
    any_table: TableLike,
) -> None:
    seed_spec(any_table)
    any_table.put({"pk": RUN, "sk": RESERVATION, "route": "plan"})
    seen: list[dict[str, Any]] = []
    p = params(models={"default": "claude-haiku-5-5", "prices": PRICES})
    result = run(any_table, event("implement", implement_cb()), p=p, seen=seen)
    assert result == {"outcome": "ok"}
    no_payload(result)
    held = any_table.get(RUN, attempt_sk(1))
    assert held["patch"] == BUG_PATCH
    assert held["spec_hash"] == SPEC_HASH
    assert held["base_sha"] == BASE
    assert held["engine"] == "claude-code"
    assert held["model"] == "claude-haiku-5-5"
    assert held["billing_mode"] == "subscription"
    assert Decimal(str(held["paid_usd"])) == 0
    assert Decimal(str(held["list_usd"])) == Decimal("0.004400")
    assert held["usage"]["cache_read_tokens"] == 9000
    assert any_table.get(ready_pk(REPO_ID), BASE)["level"] == 3
    assert any_table.get(ready_pk(REPO_ID), LATEST)["level"] == 3
    [values] = seen
    assert values["OutputTokens"] == 500
    assert values["CacheReadRatio"] == 0.9
    assert values["JobMinutes"] == 1.5
    assert values["ListCostUsd"] == Decimal("0.004400")
    again = run(any_table, event("implement", implement_cb()), p=p)
    assert again == result


FILE_SIGNS_OK = [
    {"number": n, "name": f"sign {n}", "ok": True} for n in range(1, 9)
]
MEASURED = {str(n): True for n in range(9, 17)}


def reaudit_cb(**readiness: Any) -> dict[str, Any]:
    callback = implement_cb()
    callback["record"]["readiness"] = {
        "level": 1,
        "unlocks": [],
        "signs": FILE_SIGNS_OK,
        **readiness,
    }
    return callback


def test_a_reaudit_without_runtime_signs_keeps_the_measured_level() -> None:
    # A live run dropped the demo repo from its seeded L3 to L1: prepare
    # re-audited only the files (signs 9-16 never reached it) and store
    # wrote that over the seed, so the next item was R-NOT-READY.
    table = Table()
    seed_spec(table)
    table.put({"pk": RUN, "sk": RESERVATION, "route": "plan"})
    table.put(
        {
            "pk": ready_pk(REPO_ID),
            "sk": LATEST,
            "level": 3,
            "runtime_signs": MEASURED,
        }
    )
    run(table, event("implement", reaudit_cb()))
    for sk in (BASE, LATEST):
        held = table.get(ready_pk(REPO_ID), sk)
        assert held["level"] == 3
        assert "small-feature" in held["unlocks"]
        assert held["runtime_signs"] == MEASURED


def test_runtime_signs_the_audit_measured_are_stored_as_they_are() -> None:
    table = Table()
    seed_spec(table)
    table.put({"pk": RUN, "sk": RESERVATION, "route": "plan"})
    some = {"9": True, "10": True, "11": True, "12": False}
    run(table, event("implement", reaudit_cb(level=2, runtime_signs=some)))
    held = table.get(ready_pk(REPO_ID), LATEST)
    assert held["level"] == 2
    assert held["runtime_signs"] == some


def test_with_nothing_measured_a_files_only_audit_stays_as_it_is() -> None:
    table = Table()
    seed_spec(table)
    table.put({"pk": RUN, "sk": RESERVATION, "route": "plan"})
    run(table, event("implement", reaudit_cb()))
    held = table.get(ready_pk(REPO_ID), LATEST)
    assert held["level"] == 1
    assert held["runtime_signs"] == {}


def test_api_route_attempt_is_paid_at_list_price() -> None:
    table = Table()
    seed_spec(table)
    table.put({"pk": RUN, "sk": RESERVATION, "route": "api"})
    p = params(models={"default": "claude-haiku-5-5", "prices": PRICES})
    run(table, event("implement", implement_cb()), p=p)
    held = table.get(RUN, attempt_sk(1))
    assert held["billing_mode"] == "api"
    assert Decimal(str(held["paid_usd"])) == Decimal("0.004400")


def test_throttled_implement_says_how_long_to_wait() -> None:
    table = Table()
    seed_spec(table)
    reset = NOW + timedelta(hours=2)
    seen: list[dict[str, Any]] = []
    callback = implement_cb(
        is_error=True,
        error_result=f"Claude AI usage limit reached|{int(reset.timestamp())}",
    )
    result = run(table, event("implement", callback), seen=seen)
    assert result == {"outcome": "throttled", "wait_seconds": 7200 + 45}
    assert seen[0]["Throttled"] == 1
    no_payload(result)


def test_a_provider_stop_without_a_patch_is_a_result() -> None:
    # report sends a plan-limit stop as success with no patch (MJ-6)
    table = Table()
    seed_spec(table)
    reset = NOW + timedelta(hours=1)
    callback = implement_cb(
        is_error=True,
        error_result=f"Claude AI usage limit reached|{int(reset.timestamp())}",
    )
    for key in ("patch", "patch_bytes", "patch_sha256"):
        del callback["record"][key]
    callback["provider_stop"] = "throttled"
    result = run(table, event("implement", callback))
    assert result == {"outcome": "throttled", "wait_seconds": 3600 + 45}
    no_payload(result)
    stored = table.get(RUN, attempt_sk(1))
    assert "patch" not in stored and stored["outcome"] == "throttled"


def test_a_callback_needs_a_patch_or_a_provider_stop() -> None:
    table = Table()
    seed_spec(table)
    callback = implement_cb()
    callback["provider_stop"] = "throttled"  # with a patch: refused
    with pytest.raises(CallbackRejected):
        run(table, event("implement", callback))
    callback = implement_cb()
    for key in ("patch", "patch_bytes", "patch_sha256"):
        del callback["record"][key]  # no patch and no stop: refused
    with pytest.raises(CallbackRejected):
        run(table, event("implement", callback))


def test_throttle_without_a_reset_waits_the_default() -> None:
    table = Table()
    seed_spec(table)
    callback = implement_cb(is_error=True, error_result="rate limit")
    result = run(table, event("implement", callback))
    assert result["wait_seconds"] == store.DEFAULT_WAIT_S + 45


def test_spend_limit_and_spec_mismatch_stop_the_item() -> None:
    table = Table()
    seed_spec(table)
    callback = implement_cb(
        is_error=True,
        api_error_status=400,
        error_result="You have reached your specified API usage limits",
    )
    assert run(table, event("implement", callback)) == {
        "outcome": "budget_exceeded"
    }
    table.put({**table.get(PK, SPEC), "spec_hash": "f" * 64})
    assert run(table, event("implement", implement_cb(), attempt=2)) == {
        "outcome": "spec_mismatch"
    }


def test_implement_while_paused_is_stored_then_paused() -> None:
    table = Table()
    seed_spec(table)
    result = run(
        table, event("implement", implement_cb()), p=params(pause="true")
    )
    assert result == {"outcome": "paused"}
    assert table.get(RUN, attempt_sk(1))["patch"] == BUG_PATCH


# --- verify ------------------------------------------------------------------------


def test_verify_pass_writes_evidence_and_review(any_table: TableLike) -> None:
    seed_spec(any_table)
    result = run(any_table, event("verify", verify_cb()))
    assert result == {"outcome": "pass"}
    held = any_table.get(RUN, verify_sk(1, 0))
    assert held["outcome"] == "pass"
    assert held["tree"] == TREE
    assert held["base_sha"] == BASE
    assert held["checks"] == [{"name": "checks", "ok": True}]
    assert held["holdouts"] == {"passed": 3, "total": 3}
    assert held["tests"] == {"before": 120, "after": 121}
    assert held["run_id"] == "777"
    raw = any_table.get(RUN, review_sk(1, 0))["raw"]
    assert json.loads(raw) == {"findings": [], "summary": "fine"}


def test_verify_fail_counts_a_verify_failure() -> None:
    table = Table()
    seed_spec(table)
    seen: list[dict[str, Any]] = []
    result = run(table, event("verify", verify_cb("fail")), seen=seen)
    assert result == {"outcome": "fail"}
    assert seen == [{"VerifyFailures": 1}]
    assert table.get(RUN, review_sk(1, 0)) is None
    assert table.get(RUN, verify_sk(1, 0))["holdouts"] == {
        "passed": 1,
        "total": 3,
    }


def test_verify_of_another_spec_is_rejected() -> None:
    table = Table()
    table.put({"pk": PK, "sk": SPEC, "spec_hash": "f" * 64})
    with pytest.raises(CallbackRejected, match="spec hash"):
        run(table, event("verify", verify_cb()))


def test_store_refuses_stages_it_does_not_take() -> None:
    with pytest.raises(ValueError):
        run(Table(), event("review", {}))


# --- the engine that ran ---------------------------------------------------------


@pytest.mark.parametrize("engine", ["scripted", "claude-code", "api"])
def test_think_rows_keep_the_engine(engine: str) -> None:
    table = Table()
    table.put({"pk": RUN, "sk": "TRIAGE#0", "prompt": "p"})
    callback = {**base("think"), "engine": engine, "record": {"raw": "{}"}}
    run(table, event("triage", callback))
    assert table.get(RUN, "TRIAGE#0")["engine"] == engine


def test_a_think_without_an_engine_is_claude_code() -> None:
    table = Table()
    table.put({"pk": RUN, "sk": "DRAFT#0", "prompt": "p"})
    run(table, event("draft", {**base("think"), "record": {"raw": "{}"}}))
    assert table.get(RUN, "DRAFT#0")["engine"] == "claude-code"


def test_a_scripted_verify_stores_a_scripted_review() -> None:
    table = Table()
    seed_spec(table)
    run(table, event("verify", verify_cb(engine="scripted")))
    assert table.get(RUN, review_sk(1, 0))["engine"] == "scripted"


def test_a_scripted_implement_is_never_paid_even_on_the_api_route() -> None:
    table = Table()
    seed_spec(table)
    table.put({"pk": RUN, "sk": RESERVATION, "route": "api"})
    p = params(models={"default": "claude-haiku-5-5", "prices": PRICES})
    callback = {**implement_cb(), "engine": "scripted"}
    assert run(table, event("implement", callback), p=p) == {"outcome": "ok"}
    held = table.get(RUN, attempt_sk(1))
    assert held["engine"] == "scripted"
    assert Decimal(str(held["paid_usd"])) == 0
    assert held["billing_mode"] == "api"


@pytest.mark.parametrize(
    ("stage", "callback"),
    [
        ("implement", {**implement_cb(), "engine": "api"}),
        ("implement", {**implement_cb(), "engine": "harness"}),
        ("verify", verify_cb(engine="Scripted")),
    ],
)
def test_an_engine_outside_the_closed_set_is_rejected(
    stage: str, callback: dict[str, Any]
) -> None:
    table = Table()
    seed_spec(table)
    with pytest.raises(CallbackRejected, match=r"engine \(literal_error\)"):
        run(table, event(stage, callback))
