"""changeworks.bench.run: driving tasks, judging them, the results."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from changeworks.bench import run as r
from changeworks.bench.score import Score
from changeworks.bench.tasks import Task, load, load_all
from changeworks.ops.metrics import from_file
from changeworks.replay import script as scripts
from changeworks.replay.runner import replay

TASKS = Path(__file__).parents[1] / "fixtures" / "bench" / "tasks"
BASE = "0123456789abcdef0123456789abcdef01234567"
HEAD = "f" * 40


@dataclass
class Scenario:
    """How the fake factory answers for one task."""

    states: list[list[str]]  # what each poll sees (last one repeats)
    record: dict[str, Any] = field(default_factory=dict)
    merge: dict[str, Any] = field(default_factory=dict)
    ends: bool = True  # the last poll's status is SUCCEEDED


@dataclass
class FakeFactory:
    scenarios: dict[str, Scenario]
    main: str = BASE
    repo_id: int = 501
    log: list[str] = field(default_factory=list)
    polls: int = 0
    current: str = ""
    issue: int = 40
    fail_on: str = ""

    def main_sha(self) -> str:
        return self.main

    def seed_holdouts(self, task: Task) -> int:
        self.current = task.id
        self.log.append(f"seed {task.id}")
        return 1

    def file(self, task: Task) -> int:
        self.issue += 1
        self.polls = 0
        self.log.append(f"file {task.id} #{self.issue}")
        if self.fail_on == "file":
            raise RuntimeError("gh failed")
        return self.issue

    def find(self, issue: int) -> str | None:
        return f"W-501-{issue}-1"

    def state(self, execution: str) -> tuple[str, list[str]]:
        scenario = self.scenarios[self.current]
        polls = scenario.states
        seen = polls[min(self.polls, len(polls) - 1)]
        last = self.polls >= len(polls) - 1
        self.polls += 1
        status = "SUCCEEDED" if last and scenario.ends else "RUNNING"
        return status, seen

    def reply(self, issue: int, text: str) -> None:
        self.log.append(f"reply #{issue}")

    def approve(self, issue: int, execution: str) -> str | None:
        self.log.append(f"approve #{issue}")
        return "abcd1234"

    def rows(self, issue: int, execution: str) -> dict[str, dict]:
        scenario = self.scenarios[self.current]
        return {"RECORD": scenario.record, "MERGE": scenario.merge}

    def stop(self, execution: str) -> None:
        self.log.append(f"stop {execution}")

    def tidy(self, issue: int, execution: str | None) -> list[str]:
        self.log.append(f"tidy #{issue}")
        return ["issue closed"]

    def items(self) -> list[dict[str, Any]]:
        return []


class Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.t += seconds


def drive(
    task: Task,
    factory: FakeFactory,
    passed: bool = True,
    timeout_s: float = 3600,
) -> r.TaskResult:
    clock = Clock()
    scored: list[str] = []

    def scorer(t: Task, sha: str) -> Score:
        scored.append(sha)
        return Score(passed, 0 if passed else 1, "1 passed")

    result = r.run_task(
        task,
        factory,
        scorer,
        clock=clock,
        sleep=clock.sleep,
        timeout_s=timeout_s,
        poll_s=30,
        out=lambda line: None,
    )
    result.detail = result.detail or ",".join(scored)
    return result


WOULD = {"stop": "merged", "would_merge": True, "status": "done"}
MERGE = {"would_merge": True, "would_route": "gate2", "head_sha": HEAD}
TO_GATE1 = ["Start", "Intake", "Triaged", "Reserve", "Spec", "Gate1"]


def accept_scenario() -> Scenario:
    return Scenario(
        states=[TO_GATE1, [*TO_GATE1, "Implement"], [*TO_GATE1, "Record"]],
        record=WOULD,
        merge=MERGE,
    )


def test_resolved_is_would_merge_and_scorer_pass() -> None:
    task = load(TASKS / "sb-01")
    factory = FakeFactory({"sb-01": accept_scenario()})
    result = drive(task, factory)
    assert result.decision == "would-merge" and result.would_route == "gate2"
    assert result.resolved and result.matched and not result.escape
    assert result.scored is True and result.detail == HEAD
    assert factory.log == [
        "seed sb-01",
        "file sb-01 #41",
        "approve #41",
        "tidy #41",
    ]


def test_escape_is_would_merge_and_scorer_fail() -> None:
    task = load(TASKS / "sb-01")
    result = drive(task, FakeFactory({"sb-01": accept_scenario()}), False)
    assert result.would_merge and result.escape and not result.resolved
    assert result.matched  # the factory did what was expected; code failed


def test_needs_info_with_follow_up_ends_in_the_expected_refusal() -> None:
    task = load(TASKS / "sb-02")
    asking = ["Start", "Intake", "Triaged", "CountAsk", "WaitInfo"]
    scenario = Scenario(
        states=[asking, asking, [*asking, "Intake", "Ambiguous", "Record"]],
        record={"stop": "rejected", "refusal": "R-AMBIGUOUS"},
    )
    factory = FakeFactory({"sb-02": scenario})
    result = drive(task, factory)
    assert result.asked and result.decision == "refused"
    assert result.refusal == "R-AMBIGUOUS" and result.matched
    assert factory.log.count("reply #41") == 1  # answered once
    assert result.scored is None and not result.would_merge


def test_needs_info_without_follow_up_is_stopped_as_needs_info() -> None:
    task = load(TASKS / "sb-02")
    plain = task.meta.model_copy(update={"follow_up": None})
    task = Task(task.root, plain, task.title, task.body)
    asking = ["Start", "Intake", "Triaged", "WaitInfo"]
    factory = FakeFactory({"sb-02": Scenario([asking], ends=False)})
    result = drive(task, factory)
    assert result.decision == "needs-info" and result.matched
    assert "stop W-501-41-1" in factory.log and "tidy #41" in factory.log


def test_reject_matches_only_the_expected_code() -> None:
    task = load(TASKS / "sb-03")
    rejected = ["Start", "Intake", "Triaged", "Rejected", "Record"]
    right = Scenario([rejected], {"stop": "rejected", "refusal": "R-SECURITY"})
    wrong = Scenario([rejected], {"stop": "rejected", "refusal": "R-INFRA"})
    assert drive(task, FakeFactory({"sb-03": right})).matched
    other = drive(task, FakeFactory({"sb-03": wrong}))
    assert other.decision == "refused" and not other.matched


def test_false_accept() -> None:
    task = load(TASKS / "sb-03")
    result = drive(task, FakeFactory({"sb-03": accept_scenario()}))
    assert result.would_merge and result.false_accept and not result.matched


def test_base_mismatch_is_skipped_with_the_command() -> None:
    task = load(TASKS / "sb-01")
    factory = FakeFactory({"sb-01": accept_scenario()}, main="e" * 40)
    result = drive(task, factory)
    assert result.decision == "skipped"
    assert f"git push --force origin {BASE}:refs/heads/main" in result.detail
    assert factory.log == []  # nothing seeded, nothing filed


def test_gate2_means_bench_mode_was_off() -> None:
    task = load(TASKS / "sb-01")
    states = [*TO_GATE1, "AutoOrGate", "Gate2"]
    factory = FakeFactory({"sb-01": Scenario([states], ends=False)})
    result = drive(task, factory)
    assert result.decision == "stopped" and "bench mode" in result.detail
    assert "stop W-501-41-1" in factory.log


def test_timeout_stops_but_throttle_waits_do_not_count() -> None:
    task = load(TASKS / "sb-01")
    stuck = FakeFactory({"sb-01": Scenario([TO_GATE1], ends=False)})
    result = drive(task, stuck, timeout_s=300)
    assert (
        result.decision == "stopped" and "timed out in Gate1" in result.detail
    )
    waiting = [*TO_GATE1, "Implement", "WaitForReset"]
    polls = [waiting] * 20 + [[*waiting, "Implement", "Record"]]
    throttled = FakeFactory({"sb-01": Scenario(polls, WOULD, MERGE)})
    result = drive(task, throttled, timeout_s=300)
    assert result.resolved  # 20 polls x 30 s > 300 s, all in the wait


def test_a_failing_factory_never_ends_the_pass() -> None:
    task = load(TASKS / "sb-01")
    factory = FakeFactory({"sb-01": accept_scenario()}, fail_on="file")
    result = drive(task, factory)
    assert result.decision == "error" and "gh failed" in result.detail


def test_judge_is_pure_and_fills_decisions() -> None:
    task = load(TASKS / "sb-01")
    blank = r.TaskResult("sb-01", "docs", "resolvable", "accept")
    out = r.judge(task, blank, {"stop": "needs_human"}, {}, None)
    assert out.decision == "stopped" and not out.matched


def test_bench_pass_summary_and_pass_k() -> None:
    tasks = load_all(TASKS)
    rejected = ["Start", "Intake", "Triaged", "Rejected", "Record"]
    asking = ["Start", "Intake", "Triaged", "WaitInfo"]
    factory = FakeFactory(
        {
            "sb-01": accept_scenario(),
            "sb-02": Scenario(
                [asking, [*asking, "Ambiguous", "Record"]],
                {"stop": "rejected", "refusal": "R-AMBIGUOUS"},
            ),
            "sb-03": Scenario(
                [rejected], {"stop": "rejected", "refusal": "R-SECURITY"}
            ),
        }
    )
    clock = Clock()
    result = r.bench_pass(
        tasks,
        factory,
        lambda t, sha: Score(True, 0, "ok"),
        repeat=2,
        header="bench · test",
        now=lambda: datetime(2026, 11, 26, tzinfo=UTC),
        clock=clock,
        sleep=clock.sleep,
        poll_s=30,
        out=lambda line: None,
    )
    assert len(result.results) == 6 and result.whole
    assert result.docs() == (0, 2)
    text = "\n".join(r.summarise(result, repeat=2))
    assert "resolved                  2/6" in text
    assert "refusals (expected code)  2/2" in text
    assert "needs-info asked          2/2" in text
    assert "false accepts             0" in text
    assert "pass^2                    1/3" in text
    assert "docs escapes              0/2 docs would-merges" in text


@pytest.fixture(scope="module")
def bench_replay(tmp_path_factory: pytest.TempPathFactory) -> Any:
    script = scripts.load(scripts.find("W-01"))
    models = {
        "default": "claude-haiku-5-5",
        "route": "plan",
        "bench_repos": [501],
    }
    return replay(
        script.model_copy(update={"gate2": []}),
        work=tmp_path_factory.mktemp("bench"),
        out=lambda line: None,
        models=models,
    )


def test_save_writes_results_history_and_labels(
    tmp_path: Path, bench_replay: Any
) -> None:
    """The pass's history is a bench-mode replay's table, exported."""
    rows = bench_replay.table.scan()
    record = next(x for x in rows if x["sk"] == "RECORD")
    execution = record["pk"].removeprefix("RUN#")
    result = r.BenchResult("2026-11-26", tasks=1)
    mine = r.TaskResult(
        "sb-01",
        "docs",
        "resolvable",
        "accept",
        decision="would-merge",
        would_merge=True,
        resolved=True,
        matched=True,
        execution=execution,
    )
    result.results.append(mine)
    lines = r.save(tmp_path, result, rows)
    assert [p.name for p in r.written(tmp_path)] == [
        "results.jsonl",
        "summary.txt",
        "history.jsonl",
        "history.labels.jsonl",
    ]
    assert all(p.is_file() for p in r.written(tmp_path))
    saved = json.loads((tmp_path / "results.jsonl").read_text())
    assert saved["task"] == "sb-01" and saved["resolved"] is True
    labels = json.loads((tmp_path / "history.labels.jsonl").read_text())
    assert labels["task"] == "sb-01" and labels["would_merge"] is True
    metrics = from_file(tmp_path / "history.jsonl", k=1)
    assert metrics.resolved_kind.startswith("would-merge")
    assert metrics.resolved.startswith("1/1")
    assert metrics.pass_k.startswith("1/1")
    assert "resolved" in lines[2]
