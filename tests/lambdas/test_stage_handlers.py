"""The stage handlers: kill switch, think round trip, idempotent retries."""

from __future__ import annotations

import json
from decimal import Decimal
from typing import Any

import pytest
from lambdakit import params

from changeworks.lambdas import intake, ledger, merge, publish, record, review
from changeworks.lambdas import spec as spec_lambda
from changeworks.lambdas.common import ConfigError
from changeworks.stages import (
    MERGE,
    META,
    RECORD,
    RESERVATION,
    SPEC,
    publish_sk,
    verify_sk,
)
from changeworks.state.ledger import Route, day_key, remaining
from changeworks.state.table import Table, TableLike
from tests.stages.stagekit import (
    BASE,
    EXECUTION,
    HEAD,
    ITEM,
    NOW,
    PK,
    RUN,
    FakeGitHub,
    approve_review,
    open_pr,
    seed_accepted,
    seed_gate2,
    seed_published,
    seed_ready,
    seed_review_raw,
    seed_verified,
    spec_json,
    triage_json,
)


def keys(stage: str, **counters: Any) -> dict[str, Any]:
    event = {
        "stage": stage,
        "item": dict(ITEM, installation=99),
        "round": 0,
        "attempt": 1,
        "asked": 0,
        "drafts": 0,
    }
    event.update(counters)
    return event


def no_payload(result: dict[str, Any]) -> None:
    """The ASL's ban: no body, patch, report or raw text in a result."""
    text = json.dumps(result, default=str).lower()
    for word in ("patch", "body", "report", "evidence", "holdout", "diff"):
        assert word not in text, word


# --- intake ------------------------------------------------------------------------


def test_intake_asks_for_a_think_run_then_decides_once(
    any_table: TableLike,
) -> None:
    seed_ready(any_table)
    gh = FakeGitHub()
    calls = []

    def factory() -> FakeGitHub:
        calls.append(1)
        return gh

    p = params()
    event = keys("intake")
    first = intake.run(
        event, table=any_table, gh=factory, params=p, now=lambda: NOW
    )
    assert first == {"outcome": "think"}
    asked = any_table.get(RUN, "TRIAGE#0")
    assert asked["schema"] and asked["prompt"]
    assert "raw" not in asked

    any_table.put({**asked, "raw": triage_json()})
    second = intake.run(
        event, table=any_table, gh=factory, params=p, now=lambda: NOW
    )
    assert second == {"outcome": "accept"}
    posted = list(gh.calls)
    again = intake.run(
        event, table=any_table, gh=factory, params=p, now=lambda: NOW
    )
    assert again == second
    assert gh.calls == posted  # a retry reads the stored decision
    assert len(calls) == 2
    no_payload(second)


def test_intake_new_question_round_asks_the_model_again() -> None:
    table = Table()
    seed_ready(table)
    table.put({"pk": RUN, "sk": "TRIAGE#0", "raw": triage_json()})
    event = keys("intake", asked=1)
    result = intake.run(
        event, table=table, gh=FakeGitHub, params=params(), now=lambda: NOW
    )
    assert result == {"outcome": "think"}
    assert table.get(RUN, "TRIAGE#1")["prompt"]


def test_paused_stages_say_paused_before_anything() -> None:
    table = Table()
    p = params(pause="true")

    def never() -> FakeGitHub:
        raise AssertionError("GitHub must not be built while paused")

    assert intake.run(keys("intake"), table=table, gh=never, params=p) == {
        "outcome": "paused"
    }
    assert spec_lambda.run(keys("spec"), table=table, gh=never, params=p) == {
        "outcome": "paused"
    }
    assert ledger.run(keys("reserve"), table=table, params=p) == {
        "outcome": "paused"
    }
    assert review.run(keys("review"), table=table, params=p) == {
        "outcome": "paused"
    }
    assert publish.run(keys("publish"), table=table, gh=never, params=p) == {
        "outcome": "paused"
    }
    for stage in ("route", "merge"):
        assert merge.run(keys(stage), table=table, gh=never, params=p) == {
            "outcome": "paused"
        }
    assert table._items == {}


def test_unreadable_pause_parameter_is_paused() -> None:
    p = params(pause=None)
    assert ledger.run(keys("reserve"), table=Table(), params=p) == {
        "outcome": "paused"
    }


# --- spec ------------------------------------------------------------------------


def test_spec_think_round_trip_posts_once(any_table: TableLike) -> None:
    seed_accepted(any_table)
    gh = FakeGitHub()
    p = params()
    event = keys("spec")
    result = spec_lambda.run(
        event, table=any_table, gh=lambda: gh, params=p, now=lambda: NOW
    )
    assert result == {"outcome": "think"}
    assert gh.posted == []
    asked = any_table.get(RUN, "DRAFT#0")
    any_table.put({**asked, "raw": spec_json()})
    result = spec_lambda.run(
        event, table=any_table, gh=lambda: gh, params=p, now=lambda: NOW
    )
    assert result["outcome"] == "ok"
    assert result["spec8"] == any_table.get(PK, SPEC)["spec8"]
    again = spec_lambda.run(
        event, table=any_table, gh=lambda: gh, params=p, now=lambda: NOW
    )
    assert again == result
    assert len(gh.posted) == 1
    no_payload(result)


def test_spec_invalid_draft_and_missing_triage_fail_with_a_code() -> None:
    table = Table()
    seed_accepted(table)
    table.put({"pk": RUN, "sk": "DRAFT#0", "raw": "not json"})
    result = spec_lambda.run(
        keys("spec"), table=table, gh=FakeGitHub, params=params()
    )
    assert result == {"outcome": "failed", "reason": "invalid_draft"}
    assert table.get(RUN, "DRAFT#0")["problem"]

    empty = Table()
    result = spec_lambda.run(
        keys("spec"), table=empty, gh=FakeGitHub, params=params()
    )
    assert result == {"outcome": "failed", "reason": "no_accepted_triage"}


# --- ledger ------------------------------------------------------------------------


def test_ledger_reserves_once_per_execution(any_table: TableLike) -> None:
    p = params()
    event = keys("reserve")
    assert ledger.run(event, table=any_table, params=p, now=lambda: NOW) == {
        "outcome": "ok",
        "route": "plan",
    }
    held = any_table.get(RUN, RESERVATION)
    assert held["route"] == "plan"
    assert held["id"] == EXECUTION
    left = remaining(any_table, *_runs_key())
    assert (
        ledger.run(event, table=any_table, params=p, now=lambda: NOW)[
            "outcome"
        ]
        == "ok"
    )
    assert remaining(any_table, *_runs_key()) == left


def _runs_key() -> tuple[str, str]:
    from changeworks.state.ledger import RUNS_PK

    return RUNS_PK, day_key("2026-11-25")


def test_ledger_api_route_uses_the_class_budget_and_refuses_over_caps() -> (
    None
):
    table = Table()
    seed_accepted(table)
    p = params(models={"route": "api"}, caps={"day_usd": "0.15"})
    event = keys("reserve")
    assert ledger.run(event, table=table, params=p, now=lambda: NOW) == {
        "outcome": "ok",
        "route": "api",
    }
    held = table.get(RUN, RESERVATION)
    assert Decimal(str(held["amount"])) == Decimal("0.10")
    assert held["route"] == Route.API.value

    other = dict(ITEM, execution="W-501-7-2")
    second = ledger.run(
        {**event, "item": other}, table=table, params=p, now=lambda: NOW
    )
    assert second["outcome"] == "budget"
    assert second["reason"]


def test_ledger_bad_route_is_a_config_error() -> None:
    with pytest.raises(ConfigError, match="models.route"):
        ledger.run(
            keys("reserve"),
            table=Table(),
            params=params(models={"route": "x"}),
        )


# --- review ------------------------------------------------------------------------


def test_review_reads_the_stored_raw_output_only() -> None:
    table = Table()
    raw = json.dumps({"findings": [], "summary": "fine"})
    seed_review_raw(table, raw)
    result = review.run(keys("review"), table=table, params=params())
    assert result["outcome"] == "pass"
    seed_review_raw(table, None, attempt=2)
    result = review.run(
        keys("review", attempt=2), table=table, params=params()
    )
    assert result == {"outcome": "needs_human", "reason": "invalid_review"}


# --- publish -----------------------------------------------------------------------


def test_publish_pushes_once_per_verify_run(any_table: TableLike) -> None:
    seed_accepted(any_table)
    seed_verified(any_table)
    any_table.put({**any_table.get(RUN, verify_sk(1, 0)), "run_id": "111"})
    gh = FakeGitHub()
    p = params()
    event = keys("publish")
    first = publish.run(
        event, table=any_table, gh=lambda: gh, params=p, now=lambda: NOW
    )
    assert first == {"outcome": "ok", "pr": 12}
    assert any_table.get(RUN, publish_sk(1, 0))["verify_run"] == "111"

    def never() -> FakeGitHub:
        raise AssertionError("a retry must not push again")

    again = publish.run(event, table=any_table, gh=never, params=p)
    assert again == first
    # a re-verify with the same counters (Gate 2's new_push) publishes again
    any_table.put({**any_table.get(RUN, verify_sk(1, 0)), "run_id": "222"})
    third = publish.run(
        event, table=any_table, gh=lambda: gh, params=p, now=lambda: NOW
    )
    assert third == first
    assert gh.names().count("push_patch") == 2


# --- route and merge -------------------------------------------------------------


def test_route_requests_review_from_the_approvers() -> None:
    table = Table()
    seed_published(table)
    gh = FakeGitHub()
    open_pr(gh)
    gh.branches["main"] = BASE
    p = params(approvers=["maintainer", "second"])
    result = merge.run(keys("route"), table=table, gh=lambda: gh, params=p)
    assert result == {"outcome": "gate2"}
    assert ("request_review", (12, ("maintainer", "second"))) in gh.calls


def test_merge_merges_once(any_table: TableLike) -> None:
    seed_published(any_table)
    seed_gate2(any_table)
    gh = FakeGitHub()
    open_pr(gh, draft=False)
    gh.reviews = [approve_review(commit=HEAD)]
    p = params()
    event = keys("merge")
    result = merge.run(
        event, table=any_table, gh=lambda: gh, params=p, now=lambda: NOW
    )
    assert result == {"outcome": "merged", "pr": 12}
    assert any_table.get(PK, MERGE)["execution"] == EXECUTION

    def never() -> FakeGitHub:
        raise AssertionError("a retry must not merge again")

    assert merge.run(event, table=any_table, gh=never, params=p) == result
    assert gh.names().count("merge_pull") == 1


def test_merge_rejects_other_stages() -> None:
    with pytest.raises(ValueError):
        merge.run(
            keys("publish"), table=Table(), gh=FakeGitHub, params=params()
        )


# --- record ------------------------------------------------------------------------


def test_record_settles_even_when_paused_and_counts_metrics_once(
    any_table: TableLike,
) -> None:
    seed_accepted(any_table)
    ledger.run(
        keys("reserve"), table=any_table, params=params(), now=lambda: NOW
    )
    seen: list[dict[str, Any]] = []
    stub = record.NoLabels()
    event = {"stage": "record", "item": dict(ITEM), "stop": "needs_human"}
    result = record.run(
        event,
        table=any_table,
        gh=lambda: stub,
        now=lambda: NOW,
        metric=seen.append,
    )
    assert result == {"outcome": "recorded", "status": "failed"}
    assert any_table.get(RUN, RECORD)["stop"] == "needs_human"
    assert any_table.get(PK, META)["status"] == "failed"
    assert seen == [{"NeedsHuman": 1, "Failed": 1}]
    record.run(
        event,
        table=any_table,
        gh=lambda: stub,
        now=lambda: NOW,
        metric=seen.append,
    )
    assert len(seen) == 1
    assert any_table.get(RUN, RECORD)["settled"]["duplicate"] is True


def test_record_without_app_key_mirrors_no_labels() -> None:
    # the stack grants record the app key; NoLabels is the fallback
    assert record.may_read_app_key()
    table = Table()
    stub = record.NoLabels()
    seen: list[dict[str, Any]] = []
    event = {"stage": "record", "item": dict(ITEM), "stop": "merged"}
    record.run(event, table=table, gh=lambda: stub, metric=seen.append)
    assert seen == [{"Merged": 1}]
    assert stub.skipped  # the labels it would have written


def test_record_without_a_stop_records_failed() -> None:
    table = Table()
    event = {"stage": "record", "item": dict(ITEM), "stop": None}
    result = record.run(
        event, table=table, gh=record.NoLabels, metric=lambda v: None
    )
    assert result["status"] == "failed"
