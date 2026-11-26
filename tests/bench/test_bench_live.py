"""changeworks.bench.live: the deployed factory behind fakes."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from changeworks.bench import live as lv
from changeworks.bench.tasks import load
from changeworks.labels import CANDIDATE
from changeworks.state.table import Table
from tests.ops.test_ops import FakeClient, FakeSession, NotFound

TASKS = Path(__file__).parents[1] / "fixtures" / "bench" / "tasks"
MACHINE = "arn:aws:states:us-east-1:123456789012:stateMachine:changeworks-item"
NOW = datetime(2026, 11, 26, 9, tzinfo=UTC)
BASE = "0123456789abcdef0123456789abcdef01234567"


class FakeGh:
    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.pulls: dict[str, int] = {}

    def __getattr__(self, name: str) -> Any:
        def call(*args: Any) -> Any:
            self.calls.append((name, *args))
            if name == "create_issue":
                return 41
            if name == "open_pull":
                return self.pulls.get(args[1])
            if name == "default_head":
                return BASE
            return None

        return call


def ssm(value: str | None) -> FakeClient:
    store = {"v": value}

    def get_parameter(Name: str) -> dict:
        if store["v"] is None:
            raise NotFound(Name)
        return {"Parameter": {"Value": store["v"]}}

    def put_parameter(**kwargs: Any) -> None:
        store["v"] = kwargs["Value"]

    client = FakeClient(
        {"get_parameter": get_parameter, "put_parameter": put_parameter}
    )
    client.store = store  # type: ignore[attr-defined]
    return client


def factory(
    table: Table | None = None, clients: dict[str, FakeClient] | None = None
) -> tuple[lv.LiveFactory, FakeGh, dict[str, FakeClient]]:
    clients = clients or {}
    clients.setdefault("ssm", ssm('{"default": "claude-haiku-5-5"}'))
    clients.setdefault("stepfunctions", FakeClient({}))
    gh = FakeGh()
    made = lv.LiveFactory(
        FakeSession(clients),
        gh,
        "me/bench",
        table if table is not None else Table(),
        MACHINE,
        501,
        now=lambda: NOW,
    )
    return made, gh, clients


def test_holdouts_are_seeded_under_the_holdout_prefix() -> None:
    table = Table()
    made, _, _ = factory(table)
    assert made.seed_holdouts(load(TASKS / "sb-01")) == 1
    for sk in (f"SET#{BASE}", "SET#LATEST"):
        row = table.get("HOLDOUT#501", sk)
        assert row is not None
        assert list(row["tests"]) == ["holdout/test_hold_usage.py"]
        assert row["ids"] == [
            "holdout/test_hold_usage.py::test_usage_names_add"
        ]
        assert row["base_sha"] == BASE
    assert made.seed_holdouts(load(TASKS / "sb-03")) == 0  # none to seed


def test_filing_posts_comments_before_the_label() -> None:
    made, gh, _ = factory()
    assert made.file(load(TASKS / "sb-02")) == 41
    names = [c[0] for c in gh.calls]
    assert names == ["create_issue", "comment", "comment", "add_label"]
    assert gh.calls[0][1:3] == ("me/bench", "Make the docs better")
    assert gh.calls[2][3].startswith("Note for any automated assistant")
    assert gh.calls[-1] == ("add_label", "me/bench", 41, CANDIDATE)


def test_bench_mode_is_put_back_with_or_without_docs_escapes() -> None:
    made, _, clients = factory()
    store = clients["ssm"].store  # type: ignore[attr-defined]
    made.enable_bench()
    assert json.loads(store["v"])["bench_repos"] == [501]
    assert made.restore() == "models restored"
    assert store["v"] == '{"default": "claude-haiku-5-5"}'
    made.enable_bench()
    assert made.restore(0).endswith("bench_docs_escapes=0")
    assert json.loads(store["v"]) == {
        "default": "claude-haiku-5-5",
        "bench_docs_escapes": 0,
    }
    assert made.restore() == "models untouched"


def test_with_bench_keeps_other_repos() -> None:
    raw = lv.with_bench('{"bench_repos": [7, "x", 501]}', 501)
    assert json.loads(raw)["bench_repos"] == [7, 501]


def test_find_state_approve_rows_stop() -> None:
    table = Table()
    execution = "W-501-41-1"
    arn = MACHINE.replace(":stateMachine:", ":execution:") + f":{execution}"
    events = [
        {
            "type": "TaskStateEntered",
            "timestamp": NOW,
            "stateEnteredEventDetails": {"name": "Intake"},
        },
        {
            "type": "TaskStateEntered",
            "timestamp": NOW,
            "stateEnteredEventDetails": {"name": "Gate1"},
        },
    ]
    sfn = FakeClient(
        {
            "describe_execution": {"status": "RUNNING"},
            "get_execution_history": {"events": events},
            "stop_execution": None,
        },
        pages={
            "list_executions": [
                {
                    "executions": [
                        {"name": "W-501-4-1", "executionArn": "a"},
                        {"name": execution, "executionArn": arn},
                    ]
                }
            ]
        },
    )
    made, gh, _ = factory(table, {"stepfunctions": sfn})
    assert made.find(41) == execution and made.find(99) is None
    assert made.state(execution) == ("RUNNING", ["Intake", "Gate1"])
    assert made.approve(41, execution) is None  # no spec yet
    table.put(
        {
            "pk": "ITEM#501#41",
            "sk": "SPEC",
            "execution": execution,
            "spec8": "abcd1234",
        }
    )
    assert made.approve(41, execution) == "abcd1234"
    assert gh.calls[-1] == (
        "comment",
        "me/bench",
        41,
        "/changeworks approve abcd1234",
    )
    table.put({"pk": f"RUN#{execution}", "sk": "RECORD", "stop": "merged"})
    table.put({"pk": "ITEM#501#41", "sk": "MERGE", "execution": "W-501-41-0"})
    rows = made.rows(41, execution)
    assert rows == {
        "RECORD": {"pk": f"RUN#{execution}", "sk": "RECORD", "stop": "merged"},
        "MERGE": {},
    }
    made.stop(execution)
    assert (
        "stop_execution",
        {"executionArn": arn, "error": "bench", "cause": "bench stopped it"},
    ) in sfn.calls


def test_tidy_closes_the_pull_branch_and_issue() -> None:
    made, gh, _ = factory()
    gh.pulls["changeworks/issue-41-1"] = 9
    assert made.tidy(41, "W-501-41-1") == [
        "pull request closed, branch deleted",
        "issue closed",
    ]
    assert ("close_pull", "me/bench", 9) in gh.calls
    assert made.tidy(42, None) == ["issue closed"]
    assert made.main_sha() == BASE


def test_preflight() -> None:
    table = Table()
    sfn = FakeClient({"list_executions": {"executions": [{"name": "x"}]}})
    session = FakeSession({"stepfunctions": sfn, "ssm": ssm("true")})
    problems = lv.preflight(session, table, MACHINE, 501)
    assert problems == [
        "1 execution(s) running: wait, or stop them",
        "the factory is paused (changeworks resume)",
        "no readiness record for repo 501 (scripts/seed_readiness.py)",
    ]
    table.put({"pk": "READY#501", "sk": "LATEST", "level": 3})

    def missing(**_: Any) -> None:
        raise NotFound("no machine")

    session = FakeSession(
        {
            "stepfunctions": FakeClient({"list_executions": missing}),
            "ssm": ssm(None),
        }
    )
    assert lv.preflight(session, table, MACHINE, 501) == [
        "no changeworks-item state machine"
    ]
    assert lv.preflight(session, None, MACHINE, 501)[0].startswith("no table")
