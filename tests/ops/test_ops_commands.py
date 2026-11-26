"""status, cost, metrics, autonomy and history --remote (DESIGN §2.8).

The tables are real: replays of W-01 (merged), W-02 (a throttled rerun)
and W-03 (needs-info, then R-AMBIGUOUS) leave the rows the deployed
stages would.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from changeworks.core.factory.history import read, runs
from changeworks.ops import autonomy as au
from changeworks.ops import cost as co
from changeworks.ops import history as hi
from changeworks.ops import metrics as me
from changeworks.ops import status as st
from changeworks.ops.records import group, job_minutes, throttles
from changeworks.replay import script as scripts
from changeworks.replay.runner import replay
from changeworks.state.table import Table
from tests.ops.test_ops import FakeClient, FakeSession, NotFound

MACHINE = "arn:aws:states:us-east-1:123456789012:stateMachine:changeworks-item"
NOW = datetime(2026, 11, 26, 12, tzinfo=UTC)


@pytest.fixture(scope="module")
def tables(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Table]:
    found = {}
    for name in ("W-01", "W-02", "W-03"):
        script = scripts.load(scripts.find(name))
        result = replay(
            script,
            work=tmp_path_factory.mktemp(name),
            out=lambda line: None,
        )
        assert result.ok
        found[name] = result.table
    return found


# --- records and history ------------------------------------------------------


def test_group_reads_one_run_per_execution(tables: dict[str, Table]) -> None:
    (run,) = group(tables["W-02"].scan())
    assert run.execution == "W-501-7-1" and run.route() == "plan"
    assert len(run.rows("ATTEMPT")) == 2 and throttles(run) == 1
    assert job_minutes(run) >= 1


def test_history_export_round_trips_through_core_read(
    tables: dict[str, Table], tmp_path: Path
) -> None:
    events, tags = hi.export(tables["W-01"].scan())
    stages = [e.stage for e in events]
    assert stages[0] == "intake" and stages[-1] == "ship"
    for stage in ("triage", "spec", "approve", "implement", "verify"):
        assert stage in stages
    assert "release" in stages and events[-1].outcome == "merged"
    assert {e.run for e in events} == {"W-501-7-1"}
    assert all(e.route == "live" for e in events)  # store says claude-code
    out = tmp_path / "remote.jsonl"
    hi.write(out, events, tags)
    again = read(out)
    assert [e.model_dump() for e in again] == [e.model_dump() for e in events]
    assert list(runs(again)) == ["W-501-7-1"]
    labels = hi.read_labels(out)
    assert labels["W-501-7-1"]["route"] == "plan"
    assert labels["W-501-7-1"]["stop"] == "merged"


def test_history_holds_no_text(tables: dict[str, Table]) -> None:
    events, _ = hi.export(tables["W-03"].scan())
    for event in events:
        assert len(event.outcome) <= 40
    triage = [e.outcome for e in events if e.stage == "triage"]
    assert triage[0] == "needs_info"
    assert events[-1].stage == "ship" and events[-1].outcome == "rejected"


def test_read_labels_refuses_bad_lines(tmp_path: Path) -> None:
    out = tmp_path / "h.jsonl"
    out.write_text("")
    assert hi.read_labels(out) == {}
    hi.labels_path(out).write_text("{}\n")
    with pytest.raises(ValueError, match="names no run"):
        hi.read_labels(out)
    hi.labels_path(out).write_text("nope\n")
    with pytest.raises(ValueError, match="not JSON"):
        hi.read_labels(out)


# --- metrics ------------------------------------------------------------------


def test_metrics_from_three_replays(
    tables: dict[str, Table], tmp_path: Path
) -> None:
    events: list[Any] = []
    tags: list[dict[str, Any]] = []
    for name, table in tables.items():
        found, labelled = hi.export(table.scan())
        events += [
            e.model_copy(update={"run": f"{name}/{e.run}"}) for e in found
        ]
        tags += [{**t, "run": f"{name}/{t['run']}"} for t in labelled]
    path = tmp_path / "three.jsonl"
    hi.write(path, events, tags)
    m = me.from_file(path)
    assert m.runs == 3 and m.in_flight == 0
    assert m.resolved.startswith("2/3") and m.resolved_kind == "merged"
    assert m.refusal_codes == {"R-AMBIGUOUS": 1}
    assert m.needs_info.startswith("1/3")
    assert m.escapes.startswith("0/2")
    assert m.throttles == 1 and m.reruns == 1
    assert m.pass_k.startswith("n/a")
    text = me.render(m, source="three")
    assert "resolved (merged)" in text and "core: merged" in text


def test_metrics_pass_k_and_empty() -> None:
    assert me.pass_k(
        {"a": [True, True, True], "b": [True, False, True], "c": [True]}, 3
    ) == (1, 2)
    empty = me.compute([])
    assert empty.runs == 0
    assert "no finished runs yet" in me.render(empty)


# --- cost ---------------------------------------------------------------------


def sts() -> FakeClient:
    return FakeClient({"get_caller_identity": {"Account": "123456789012"}})


def budget(name: str, actual: str, limit: str = "5.0") -> dict[str, Any]:
    return {
        "BudgetName": name,
        "BudgetType": "COST",
        "TimeUnit": "MONTHLY",
        "BudgetLimit": {"Amount": limit, "Unit": "USD"},
        "CalculatedSpend": {"ActualSpend": {"Amount": actual, "Unit": "USD"}},
    }


def test_cost_with_nothing_deployed_prints_zeros() -> None:
    def denied(**_: Any) -> None:
        raise RuntimeError("no credentials")

    session = FakeSession({"sts": FakeClient({"get_caller_identity": denied})})
    report = co.cost(session, None, now=lambda: NOW)
    text = co.render(report)
    assert not report.deployed
    assert "nothing deployed: no table, so no runs and no spend" in text
    assert (
        "  plan       0     0         0     0.0000     0.0000        0" in text
    )
    assert "AWS month to date: 0.00 USD (nothing deployed)" in text


def test_cost_by_route_and_month_to_date(tables: dict[str, Table]) -> None:
    budgets = FakeClient(
        {
            "describe_budgets": {
                "Budgets": [
                    budget("other", "9.00"),
                    budget("ChangeworksBudget-1AB", "0.42"),
                ]
            }
        }
    )

    def unnamed(**_: Any) -> None:  # a stack from before the fixed name
        raise budgets.exceptions.NotFoundException("x")

    budgets.exceptions.NotFoundException = NotFound
    budgets.methods["describe_budget"] = unnamed
    session = FakeSession({"sts": sts(), "budgets": budgets})
    report = co.cost(session, tables["W-02"], now=lambda: NOW)
    plan = report.routes["plan"]
    assert (plan.items, plan.runs, plan.throttles) == (1, 2, 1)
    assert report.routes["api"].items == 0
    assert report.aws and report.aws.actual == Decimal("0.42")
    assert report.aws.name == "ChangeworksBudget-1AB"
    text = co.render(report)
    assert "AWS month to date: 0.42 of 5.00 USD" in text
    assert "note: 2 monthly COST budgets; showing one" not in text


def test_cost_asks_for_the_fixed_budget_name_first() -> None:
    asked: list[str] = []
    budgets = FakeClient({})

    def describe(**kw: Any) -> dict[str, Any]:
        asked.append(kw["BudgetName"])
        return {"Budget": budget(co.BUDGET_NAME, "0.10")}

    budgets.methods["describe_budget"] = describe
    found, note = co.aws_month_to_date(budgets, "1")
    assert asked == ["changeworks-monthly"]
    assert found and found.name == "changeworks-monthly" and note == ""


def test_cost_named_budget_and_missing_budget() -> None:
    budgets = FakeClient(
        {"describe_budget": {"Budget": budget("mine", "1.5")}}
    )
    found, note = co.aws_month_to_date(budgets, "1", "mine")
    assert found and found.actual == Decimal("1.5") and note == ""

    def missing(**_: Any) -> None:
        raise budgets.exceptions.NotFoundException("x")

    budgets.exceptions.NotFoundException = NotFound
    budgets.methods["describe_budget"] = missing
    assert co.aws_month_to_date(budgets, "1", "gone") == (
        None,
        "no Budget found",
    )
    report = co.CostReport(deployed=True, routes=co.spend_by_route([]))
    report.aws_note = "no Budget found"
    assert "AWS month to date: unknown (no Budget found)" in co.render(report)


def test_ledger_now_shows_opened_periods() -> None:
    items = [
        {"pk": "LEDGER#runs", "sk": "DAY#2026-11-26", "remaining": 38},
        {"pk": "LEDGER#usd", "sk": "MONTH#2026-11", "remaining": "4.75"},
        {"pk": "LEDGER#usd", "sk": "DAY#2026-11-25", "remaining": "1"},
    ]
    assert co.ledger_now(items, NOW) == {
        "plan runs left today": Decimal(38),
        "api USD left this month": Decimal("4.75"),
    }


# --- status -------------------------------------------------------------------


def entered(name: str, at: datetime) -> dict[str, Any]:
    return {
        "type": "TaskStateEntered",
        "timestamp": at,
        "stateEnteredEventDetails": {"name": name},
    }


def test_status_shows_state_age_and_gate() -> None:
    table = Table()
    table.put(
        {
            "pk": "ITEM#501#7",
            "sk": "TOKEN#gate1",
            "execution": "W-501-7-1",
            "token": "secret-token",
            "waiting_since": "2026-11-26T09:00:00+00:00",
        }
    )
    table.put(
        {
            "pk": "ITEM#501#7",
            "sk": "META",
            "execution": "W-501-7-1",
            "status": "spec-ready",
        }
    )
    sfn = FakeClient(
        {
            "get_execution_history": lambda **kw: {
                "events": [entered("Gate1", NOW - timedelta(hours=3))]
                if kw["executionArn"] == "a1"
                else [entered("Implement", NOW - timedelta(minutes=12))]
            }
        },
        pages={
            "list_executions": [
                {
                    "executions": [
                        {"name": "W-501-7-1", "executionArn": "a1"},
                        {"name": "W-501-8-1", "executionArn": "a2"},
                    ]
                }
            ]
        },
    )
    found = st.in_flight(FakeSession({"stepfunctions": sfn}), table, MACHINE)
    assert found is not None and len(found) == 2
    text = st.render(found, now=lambda: NOW)
    assert "status: 2 in flight" in text
    assert "Gate1" in text and "3h 0m" in text
    assert "waiting on Gate 1: spec approval  [spec-ready]" in text
    assert "waiting on implement run" in text
    assert "secret-token" not in text


def test_status_nothing_deployed_and_nothing_running() -> None:
    def missing(**_: Any) -> None:
        raise NotFound("x")

    class Pager:
        def paginate(self, **_: Any) -> Any:
            missing()

    sfn = FakeClient({})
    sfn.get_paginator = lambda name: Pager()  # type: ignore[method-assign]
    assert (
        st.in_flight(FakeSession({"stepfunctions": sfn}), None, MACHINE)
        is None
    )
    assert st.render(None) == (
        "status: nothing deployed (no changeworks-item state machine)"
    )
    assert st.render([]) == "status: nothing in flight"
    assert st.ago(90061) == "1d 1h" and st.ago(59) == "0m"


# --- autonomy -----------------------------------------------------------------


def merge(n: int, days: float, **extra: Any) -> dict[str, Any]:
    return {
        "pk": "REPO#501",
        "sk": f"MERGE#{n:08d}",
        "repo": "501",
        "class": "docs",
        "approved_by": "owner",
        "human_edited": False,
        "merged_at": (NOW - timedelta(days=days)).isoformat(),
        **extra,
    }


def test_autonomy_counts_watch_and_missing() -> None:
    rows = [merge(i, 20) for i in range(1, 7)]
    rows += [merge(7, 3), merge(8, 20, human_edited=True)]
    rows.append({"pk": "READY#501", "sk": "LATEST", "level": 3})
    (p,) = au.progress(rows, now=NOW, bench_docs_escapes=None)
    assert p.qualifying == 6 and p.edited == 1
    assert p.in_watch == [pytest.approx(11.0)]
    assert not p.ready
    assert p.missing() == [
        "4 more qualifying docs merge(s)",
        "no bench result (bench_docs_escapes)",
    ]
    text = au.render([p])
    assert "auto_merge supervised" in text and "6/10" in text
    assert "in escape watch: 1 (days left: 11.0)" in text


def test_autonomy_ready_and_earned() -> None:
    rows = [merge(i, 20) for i in range(1, 11)]
    rows.append({"pk": "READY#501", "sk": "LATEST", "level": 3})
    (p,) = au.progress(rows, now=NOW, bench_docs_escapes=0)
    assert p.ready
    assert "ready: the monitor grants docs on its next run" in au.render([p])
    assert au.render(None) == "autonomy: nothing deployed"
    assert "no repo has run an item yet" in au.render([])
    assert au.bench_escapes({"bench_docs_escapes": 0}) == 0
    assert au.bench_escapes({"bench_docs_escapes": True}) is None
