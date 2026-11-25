"""Record: settle once, write the run, mirror labels from the table."""

from __future__ import annotations

from decimal import Decimal

import pytest
from stagekit import (
    EXECUTION,
    ITEM,
    NOW,
    PK,
    RUN,
    FakeGitHub,
    seed_accepted,
    seed_autonomy,
)

from changeworks.stages import META, RECORD, RESERVATION, ItemRef, attempt_sk
from changeworks.stages.record import final_status, mirror_labels, record
from changeworks.state.ledger import (
    RUNS_PK,
    USD_PK,
    Route,
    day_key,
    remaining,
    reserve,
)
from changeworks.state.table import Table

DAY, MONTH = "2026-11-25", "2026-11"
D = Decimal


def hold(table: Table, route: Route) -> None:
    res = reserve(table, route, DAY, MONTH, reservation_id=EXECUTION)
    table.put({"pk": RUN, "sk": RESERVATION, **res.model_dump(mode="json")})


def attempt(table: Table, n: int, **fields) -> None:
    base = {
        "engine": "claude-code",
        "model": "claude-haiku-5-5",
        "billing_mode": "subscription",
        "paid_usd": 0,
        "list_usd": "0.04",
    }
    table.put({"pk": RUN, "sk": attempt_sk(n), **base, **fields})


@pytest.fixture
def gh() -> FakeGitHub:
    gh = FakeGitHub()
    gh.labels |= {"factory:pr-open", "type:bug", "risk:medium"}
    return gh


def test_merged_plan_run_settles_writes_record_and_labels(gh) -> None:
    table = Table()
    seed_accepted(table, status="pr-open")
    hold(table, Route.PLAN)
    attempt(table, 1)
    table.put({"pk": PK, "sk": "PR", "execution": EXECUTION, "number": 12})
    table.put(
        {"pk": PK, "sk": "MERGE", "execution": EXECUTION, "sha": "9" * 40}
    )
    result = record(ITEM, "merged", table, gh, now=NOW)
    assert result == {"outcome": "recorded", "status": "done"}
    assert remaining(table, RUNS_PK, day_key(DAY)) == 39  # one run used
    run = table.get(RUN, RECORD)
    assert run["status"] == "done" and run["pr"] == 12
    assert run["merge_sha"] == "9" * 40
    assert run["attempts"] == 1
    assert run["list_usd"] == D("0.04") and run["paid_usd"] == 0
    assert run["billing_modes"] == ["subscription"]
    assert run["settled"]["refunded"] == 0
    assert gh.labels == {
        "factory:candidate",
        "bug-report",
        "factory:done",
        "type:bug",
        "risk:medium",
        "autonomy:supervised",
    }


def test_api_run_refunds_the_unused_hold_once(gh) -> None:
    table = Table()
    seed_accepted(table)
    hold(table, Route.API)
    attempt(table, 1, billing_mode="api", paid_usd="0.03")
    attempt(table, 2, billing_mode="api", paid_usd="0.01")
    record(ITEM, "needs_human", table, gh, now=NOW)
    assert remaining(table, USD_PK, day_key(DAY)) == D("1.96")
    first = table.get(RUN, RECORD)["settled"]
    assert first["refunded"] == D("0.21") and first["duplicate"] is False
    record(ITEM, "needs_human", table, gh, now=NOW)  # a Step Functions retry
    assert remaining(table, USD_PK, day_key(DAY)) == D("1.96")
    assert table.get(RUN, RECORD)["settled"]["duplicate"] is True


def test_plan_reruns_count_as_runs(gh) -> None:
    table = Table()
    seed_accepted(table)
    hold(table, Route.PLAN)
    for n in (1, 2, 3):
        attempt(table, n)
    record(ITEM, "ci_rounds", table, gh, now=NOW)
    assert remaining(table, RUNS_PK, day_key(DAY)) == 37
    assert table.get(RUN, RECORD)["settled"]["overage"] == 2


def test_attempts_stop_at_the_first_gap(gh) -> None:
    table = Table()
    seed_accepted(table)
    attempt(table, 1)
    attempt(table, 3)
    record(ITEM, "failed", table, gh, now=NOW)
    assert table.get(RUN, RECORD)["attempts"] == 1


def test_rejected_before_reserve_settles_nothing(gh) -> None:
    table = Table()
    seed_accepted(table, status="rejected", refusal="R-SECURITY", risk=None)
    result = record(ITEM, "rejected", table, gh, now=NOW)
    assert result["status"] == "rejected"
    assert table.get(RUN, RECORD)["settled"] is None
    assert "factory:rejected" in gh.labels
    assert "reason:R-SECURITY" in gh.labels
    assert "factory:pr-open" not in gh.labels


def test_r_ambiguous_stop_is_a_rejection_with_that_reason(gh) -> None:
    table = Table()
    seed_accepted(table, status="needs-info")
    record(ITEM, "R-AMBIGUOUS", table, gh, now=NOW)
    assert table.get(PK, META)["refusal"] == "R-AMBIGUOUS"
    assert "reason:R-AMBIGUOUS" in gh.labels


@pytest.mark.parametrize(
    ("stop", "status"),
    [
        ("merged", "done"),
        ("refused_at_gate1", "closed"),
        ("refused_at_gate2", "closed"),
        ("approval_timeout", "closed"),
        ("paused", "closed"),
        ("needs_human", "failed"),
        ("ci_rounds", "failed"),
        ("budget_exceeded", "failed"),
        ("monthly_budget", "failed"),
        ("failed", "failed"),
        ("something_new", "failed"),
    ],
)
def test_stop_to_status(stop, status) -> None:
    assert final_status(stop, {})[0].value == status


def test_rejected_without_a_stored_refusal_is_failed() -> None:
    assert final_status("rejected", {})[0].value == "failed"
    assert final_status("rejected", {"refusal": "R-PERF"}) == (
        final_status("R-PERF", {})
    )


def test_paused_sets_the_flag(gh) -> None:
    table = Table()
    seed_accepted(table)
    record(ITEM, "paused", table, gh, now=NOW)
    assert {"factory:closed", "factory:paused"} <= gh.labels


def test_record_without_meta_still_records(gh) -> None:
    table = Table()
    record(ITEM, "failed", table, gh, now=NOW)
    meta = table.get(PK, META)
    assert meta["execution"] == EXECUTION and meta["status"] == "failed"
    assert "factory:failed" in gh.labels


def test_meta_of_an_older_execution_is_replaced(gh) -> None:
    table = Table()
    seed_accepted(table, execution="W-501-7-0", status="done")
    record(ITEM, "failed", table, gh, now=NOW)
    meta = table.get(PK, META)
    assert meta["execution"] == EXECUTION
    assert "class" not in meta  # nothing carried over from the old run


def test_autonomy_label_mirrors_the_repo_record(gh) -> None:
    table = Table()
    seed_accepted(table, status="pr-open")
    seed_autonomy(table, ["docs"])
    gh.labels.add("autonomy:supervised")
    mirror_labels(table, gh, ItemRef.from_event(ITEM))
    assert "autonomy:docs" in gh.labels
    assert "autonomy:supervised" not in gh.labels


def test_mirror_without_status_does_nothing(gh) -> None:
    assert mirror_labels(Table(), gh, ItemRef.from_event(ITEM)) == (
        set(),
        set(),
    )
    assert gh.calls == []
