"""Day 19: worktrees and rounds.

Every test makes a tiny git repository of its own and plays the
implementer with a few lines of Python. No test needs uv, the kit or a
model.
"""

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from pydantic import ValidationError

from changeworks.core.factory.worktree import (
    ImplementSettings,
    Round,
    commit,
    drop_worktree,
    feedback,
    implement,
    open_worktree,
    run_evidence,
    state_of,
)
from changeworks.core.harness.goal import Check
from changeworks.core.harness.repo import git, snapshot
from changeworks.core.harness.runner import RunReport

SAYS_YES = [
    Check(name="the file says yes", command="cat done.txt", must_contain="yes")
]


def make_repo(tmp_path) -> tuple[Path, Path]:
    """A repository with one commit on main, and where a worktree may go."""
    repo = tmp_path / "practice"
    repo.mkdir()
    (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
    snapshot(repo)
    return repo, tmp_path / "state" / "worktrees" / "W-01"


def write(name: str, text: str) -> Callable[[Path], None]:
    """Work for a fake runner: put this text into this file."""
    return lambda folder: (folder / name).write_text(text, encoding="utf-8")


@dataclass
class Fake:
    """A runner that does what the test says and claims what the test says."""

    work: list[Callable[[Path], None]]  # one piece of work per round
    status: str = "completed"
    reason: str = ""
    tasks: list[str] = field(default_factory=list)

    def run(self, task: str, workspace: Path) -> RunReport:
        self.tasks.append(task)
        if self.work:
            self.work.pop(0)(workspace)
        return RunReport("fake", False, self.status, self.reason, "Done.")


def test_a_worktree_is_a_folder_on_a_branch_of_its_own(tmp_path):
    repo, path = make_repo(tmp_path)
    open_worktree(repo, path, "factory/W-01", "main")
    assert (path / "app.py").read_text() == "x = 1\n"
    assert git(path, "rev-parse", "--abbrev-ref", "HEAD") == "factory/W-01\n"
    assert git(repo, "rev-parse", "--abbrev-ref", "HEAD") == "main\n"
    assert git(path, "rev-parse", "HEAD") == git(repo, "rev-parse", "main")


def test_work_in_the_worktree_leaves_main_and_your_folder_alone(tmp_path):
    repo, path = make_repo(tmp_path)
    before = state_of(repo, "main")
    open_worktree(repo, path, "factory/W-01", "main")
    write("app.py", "x = 2\n")(path)
    write("done.txt", "yes\n")(path)
    commit(path, "W-01", "Say yes", "abc123", 1)
    assert state_of(repo, "main") == before
    assert (repo / "app.py").read_text() == "x = 1\n"
    assert not (repo / "done.txt").exists()
    assert git(repo, "log", "--format=%s", "main") == "seed\n"


def test_the_state_of_main_notices_a_commit_and_an_edit(tmp_path):
    repo, _ = make_repo(tmp_path)
    before = state_of(repo, "main")
    write("app.py", "x = 3\n")(repo)  # an edit in your folder
    edited = state_of(repo, "main")
    snapshot(repo, "a commit on main")
    assert len({before, edited, state_of(repo, "main")}) == 3


def test_opening_again_throws_the_earlier_attempt_away(tmp_path):
    repo, path = make_repo(tmp_path)
    open_worktree(repo, path, "factory/W-01", "main")
    write("done.txt", "no\n")(path)
    commit(path, "W-01", "A first try", "abc123", 1)
    write("scratch.txt", "left over\n")(path)
    open_worktree(repo, path, "factory/W-01", "main")
    assert sorted(p.name for p in path.iterdir()) == [".git", "app.py"]
    assert git(path, "log", "--format=%s") == "seed\n"


def test_a_worktree_folder_deleted_by_hand_can_be_opened_again(tmp_path):
    repo, path = make_repo(tmp_path)
    open_worktree(repo, path, "factory/W-01", "main")
    git(repo, "worktree", "remove", "--force", str(path))  # as rm -rf does
    assert "factory/W-01" in git(repo, "branch", "--list")
    open_worktree(repo, path, "factory/W-01", "main")
    assert (path / "app.py").is_file()


def test_dropping_removes_the_folder_and_the_branch_and_nothing_else(tmp_path):
    repo, path = make_repo(tmp_path)
    open_worktree(repo, path, "factory/W-01", "main")
    drop_worktree(repo, path, "factory/W-01")
    assert not path.exists()
    assert git(repo, "branch", "--list") == "* main\n"
    assert (repo / "app.py").read_text() == "x = 1\n"
    drop_worktree(repo, path, "factory/W-01")  # nothing there: no error
    drop_worktree(repo, path)  # no branch named: none is looked for


def test_one_round_is_enough_when_the_evidence_holds(tmp_path):
    repo, path = make_repo(tmp_path)
    open_worktree(repo, path, "factory/W-01", "main")
    runner = Fake([write("done.txt", "yes\n")])
    status, rounds = implement("Say yes.", SAYS_YES, path, lambda n: runner, 2)
    assert status == "implemented"
    assert rounds == [Round("completed", [])]
    assert runner.tasks == ["Say yes."]


def test_a_report_is_a_claim_and_failed_evidence_is_the_next_task(tmp_path):
    repo, path = make_repo(tmp_path)
    open_worktree(repo, path, "factory/W-01", "main")
    runner = Fake([write("done.txt", "no\n"), write("done.txt", "yes\n")])
    status, rounds = implement("Say yes.", SAYS_YES, path, lambda n: runner, 2)
    assert status == "implemented" and len(rounds) == 2
    assert rounds[0].claimed == "completed"  # it said so. It was not so.
    assert rounds[0].found[0].startswith("the file says yes: the output lac")
    assert runner.tasks[1].startswith("Say yes.\nAn earlier attempt is in")
    assert "- the file says yes: the output lacks" in runner.tasks[1]


def test_the_cap_ends_the_rounds_whatever_the_runner_says(tmp_path):
    repo, path = make_repo(tmp_path)
    open_worktree(repo, path, "factory/W-01", "main")
    runner = Fake([])  # it does nothing and says "completed" every time
    status, rounds = implement("Say yes.", SAYS_YES, path, lambda n: runner, 3)
    assert status == "failed"
    assert len(rounds) == len(runner.tasks) == 3


def test_the_rounds_run_the_evidence_and_nothing_else(tmp_path):
    """A change to a file the spec does not name passes here: the spec's
    limits are checked on Day 20, by a stage this folder cannot reach."""
    repo, path = make_repo(tmp_path)
    open_worktree(repo, path, "factory/W-01", "main")
    both = [write("done.txt", "yes\n"), write("app.py", "x = 2\n")]
    runner = Fake([lambda folder: [work(folder) for work in both]])
    status, rounds = implement("Say yes.", SAYS_YES, path, lambda n: runner, 1)
    assert (status, rounds) == ("implemented", [Round("completed", [])])


def test_every_command_of_the_evidence_is_run_and_each_failure_named(
    tmp_path,
):
    checks = [
        Check(name="a file is there", command="cat a.txt"),
        Check(name="it says yes", command="cat a.txt", must_contain="yes"),
        Check(name="the folder is there", command="ls"),
    ]
    found = run_evidence(checks, tmp_path)
    assert [line.split(":")[0] for line in found] == [
        "a file is there",
        "it says yes",
    ]
    write("a.txt", "yes\n")(tmp_path)
    assert run_evidence(checks, tmp_path) == []


def test_a_question_from_the_runner_goes_to_a_person_at_once(tmp_path):
    repo, path = make_repo(tmp_path)
    open_worktree(repo, path, "factory/W-01", "main")
    runner = Fake([], "needs_human", "the model asked: yes to what?")
    status, rounds = implement("Say yes.", SAYS_YES, path, lambda n: runner, 3)
    assert status == "needs_info"
    assert rounds == [Round("needs_human", ["the model asked: yes to what?"])]


def test_a_runner_that_reports_failure_is_not_believed_either(tmp_path):
    repo, path = make_repo(tmp_path)
    open_worktree(repo, path, "factory/W-01", "main")
    runner = Fake([write("done.txt", "yes\n")], "failed", "exit code 1")
    status, rounds = implement("Say yes.", SAYS_YES, path, lambda n: runner, 2)
    assert (status, rounds) == ("implemented", [Round("failed", [])])


def test_each_round_asks_for_its_own_runner(tmp_path):
    repo, path = make_repo(tmp_path)
    open_worktree(repo, path, "factory/W-01", "main")
    asked = []

    def runner_for(n: int) -> Fake:
        asked.append(n)
        return Fake([])

    implement("Say yes.", SAYS_YES, path, runner_for, 2)
    assert asked == [1, 2]


def test_the_feedback_is_the_task_again_and_then_what_failed():
    text = feedback("Say yes.\n", ["a: exit code 1", "b: the output lacks"])
    assert text == (
        "Say yes.\n\nAn earlier attempt is in this folder. Still failing:\n"
        "- a: exit code 1\n- b: the output lacks\n"
    )


def test_the_commit_is_on_the_branch_and_its_trailers_say_what_for(tmp_path):
    repo, path = make_repo(tmp_path)
    open_worktree(repo, path, "factory/W-01", "main")
    write("done.txt", "yes\n")(path)
    commit(path, "W-01", "Say yes", "5cdb8be99c27", 2)
    said = git(repo, "log", "-1", "--format=%s%n%b", "factory/W-01")
    assert said.strip().splitlines() == [
        "W-01: Say yes",
        "Work-Item: W-01",
        "Spec-SHA256: 5cdb8be99c27",
        "Rounds: 2",
    ]
    only = "--format=%(trailers:key=Spec-SHA256,valueonly)"  # git reads them
    assert git(repo, "log", "-1", only, "factory/W-01").strip() == (
        "5cdb8be99c27"
    )
    assert git(path, "status", "--porcelain") == ""
    assert git(repo, "log", "--format=%s", "main") == "seed\n"


def test_the_implement_settings_have_a_closed_shape_and_a_cap(tmp_path):
    assert ImplementSettings().model_dump() == {
        "max_rounds": 2,
        "allow_live": False,
        "live_command": "",
    }
    with pytest.raises(ValidationError, match="max_rounds"):
        ImplementSettings(max_rounds=0)  # a loop needs a cap above zero
    with pytest.raises(ValidationError, match="rounds"):
        ImplementSettings.model_validate({"rounds": 5})
