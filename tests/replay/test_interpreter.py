"""The local ASL interpreter, and the World's refusals."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from changeworks.github.client import GitHubClient, MergeBlocked, StaticToken
from changeworks.pipeline.asl import ROLES, definition
from changeworks.replay.interpreter import (
    Interpreter,
    RuntimeFault,
    TaskFailed,
    get_path,
    resolve,
    set_path,
)
from changeworks.replay.world import REPO, World, WorldError, init_repo

ARNS = {role: f"arn:{role}" for role in ROLES}
ROLE_OF = {arn: role for role, arn in ARNS.items()}


def test_paths() -> None:
    data = {"a": {"b": 1}, "n": 2}
    assert get_path(data, "$.a.b") == 1
    assert get_path(data, "$") is data
    assert get_path({}, "$$.Task.Token", {"Task": {"Token": "t"}}) == "t"
    with pytest.raises(RuntimeFault):
        get_path(data, "$.missing")
    assert set_path(data, "$.a.c", 3) == {"a": {"b": 1, "c": 3}, "n": 2}
    assert set_path(data, None, 3) is data
    assert set_path(data, "$", {"x": 1}) == {"x": 1}
    assert data == {"a": {"b": 1}, "n": 2}  # never changed in place


def test_resolve_fills_paths_and_math_add() -> None:
    template = {"n.$": "States.MathAdd($.n, 1)", "keep": 1, "a.$": "$.a"}
    assert resolve(template, {"n": 2, "a": [1]}, {}) == {
        "n": 3,
        "keep": 1,
        "a": [1],
    }
    with pytest.raises(RuntimeFault):
        resolve({"x.$": "States.Format('{}', $.n)"}, {"n": 1}, {})


def _run(answers: dict[str, Any], data: Any = None) -> Interpreter:
    """The real definition, every task answered from ``answers``."""

    def invoke(role: str, payload: dict[str, Any], token: str | None):
        stage = payload.get("stage")
        answer = answers.get(f"{role}:{stage}", answers.get(role))
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, list):
            return answer.pop(0)
        return answer

    machine = Interpreter(definition(ARNS), ROLE_OF, invoke)
    machine.run(data or {"item": {"execution": "W-1-2-1"}})
    return machine


def test_a_lambda_error_is_caught_and_recorded() -> None:
    machine = _run(
        {
            "intake": TaskFailed("Lambda.Unknown", "boom"),
            "record": {"outcome": "recorded"},
        }
    )
    names = [v.name for v in machine.visits]
    assert names == ["Start", "Intake", "Failed", "Record", "End"]
    assert machine.visits[1].error == "Lambda.Unknown"


def test_a_run_timeout_is_run_lost() -> None:
    machine = _run(
        {
            "intake": {"outcome": "think"},
            "dispatch": TaskFailed("States.Timeout"),
            "record": {"outcome": "recorded"},
        }
    )
    assert [v.name for v in machine.visits][-4:] == [
        "Triage",
        "RunLost",
        "Record",
        "End",
    ]


def test_runtime_faults_are_not_caught() -> None:
    with pytest.raises(TaskFailed):
        _run(
            {
                "intake": TaskFailed("States.Runtime"),
                "record": {"outcome": "recorded"},
            }
        )


def test_a_loop_is_bounded() -> None:
    loop = {
        "StartAt": "A",
        "States": {"A": {"Type": "Pass", "Next": "A"}},
    }
    machine = Interpreter(loop, {}, lambda *a: None, max_steps=10)
    with pytest.raises(RuntimeFault, match="more than 10"):
        machine.run({})


def test_unsupported_state_types_are_refused() -> None:
    parallel = {"StartAt": "P", "States": {"P": {"Type": "Parallel"}}}
    with pytest.raises(RuntimeFault, match="unsupported type Parallel"):
        Interpreter(parallel, {}, lambda *a: None).run({})


def test_the_needs_info_loop_is_one_round() -> None:
    machine = _run(
        {
            "intake": {"outcome": "needs_info"},
            "gate": {"outcome": "answered"},
            "record": {"outcome": "recorded"},
        },
        data={"item": {}},
    )
    assert [v.name for v in machine.visits] == [
        "Start",
        "Intake",
        "Triaged",
        "AskedBefore",
        "CountAsk",
        "WaitInfo",
        "Intake",
        "Triaged",
        "AskedBefore",
        "Ambiguous",
        "Record",
        "End",
    ]


# --- the World -------------------------------------------------------------


def _world(tmp_path: Path) -> tuple[World, GitHubClient]:
    repo = tmp_path / "repo"
    init_repo(repo, {"a.txt": "a\n"})
    world = World(repo=repo, title="t", body="b")
    return world, GitHubClient(REPO, StaticToken("x"), world)


def test_the_world_refuses_calls_it_has_no_answer_for(tmp_path: Path) -> None:
    world, gh = _world(tmp_path)
    with pytest.raises(WorldError, match="no recorded answer"):
        world("GET", f"https://api.github.com/repos/{REPO}/hooks", {}, None)
    with pytest.raises(WorldError, match="another repository"):
        world("GET", "https://api.github.com/repos/x/y/issues/1", {}, None)
    assert gh.get_issue(7).title == "t"


def test_the_world_refuses_a_merge_on_a_moved_base(tmp_path: Path) -> None:
    world, gh = _world(tmp_path)
    base = gh.branch_sha("main")
    patch = (
        "diff --git a/a.txt b/a.txt\n--- a/a.txt\n+++ b/a.txt\n"
        "@@ -1 +1 @@\n-a\n+b\n"
    )
    pushed = gh.push_patch(base, "changeworks/issue-7-1", patch, "m")
    pr = gh.create_draft_pr("changeworks/issue-7-1", "main", "t", "b")
    world.commit_on("main", "other.txt", "x\n", "elsewhere")
    with pytest.raises(MergeBlocked) as caught:
        gh.merge_pull(pr.number, pushed.commit_sha)
    assert caught.value.base_moved
