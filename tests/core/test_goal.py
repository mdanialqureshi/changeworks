import pytest
from pydantic import ValidationError

from changeworks.core.harness.goal import (
    REFUSAL,
    Check,
    Constraints,
    Goal,
    broken,
    evaluate_goal,
    load_goal,
    missing,
)
from changeworks.core.harness.repo import snapshot

GOAL = """
id = "T-90"
end_state = "done.txt says yes."

[[evidence]]
name = "the file says yes"
command = "cat done.txt"
must_contain = "yes"

[constraints]
only_touch = ["done.txt", "tests/*"]
tests_must_not_shrink = true
"""


def make_workspace(tmp_path, goal_text=GOAL):
    """A committed workspace with one test file, and a goal file beside it."""
    workspace = tmp_path / "workspace"
    (workspace / "tests").mkdir(parents=True)
    test = "def test_old():\n    assert True\n"
    (workspace / "tests" / "test_app.py").write_text(test, encoding="utf-8")
    (workspace / "app.py").write_text("x = 1\n", encoding="utf-8")
    snapshot(workspace)
    (tmp_path / "goal.toml").write_text(goal_text, encoding="utf-8")
    return workspace, load_goal(tmp_path / "goal.toml")


def test_a_goal_file_is_read_and_a_misspelled_key_is_refused(tmp_path):
    _, goal = make_workspace(tmp_path)
    assert (goal.id, goal.evidence[0].expect_exit) == ("T-90", 0)
    assert goal.constraints.only_touch == ["done.txt", "tests/*"]
    with pytest.raises(ValidationError):
        make_workspace(tmp_path / "again", GOAL.replace("only_", "onyl_"))


def test_evidence_is_an_exit_code_and_a_piece_of_the_output(tmp_path):
    check = Check(name="says yes", command="cat done.txt", must_contain="yes")
    assert missing(check, tmp_path).startswith("exit code 1, expected 0")
    (tmp_path / "done.txt").write_text("not yet\n", encoding="utf-8")
    assert missing(check, tmp_path) == "the output lacks 'yes'\nnot yet\n"
    (tmp_path / "done.txt").write_text("yes\n", encoding="utf-8")
    assert missing(check, tmp_path) == ""
    fails = Check(name="refused", command="false", expect_exit=1)
    assert missing(fails, tmp_path) == ""
    broken_command = Check(name="typo", command="no-such-program")
    assert missing(broken_command, tmp_path).startswith("command_failed")


def test_constraints_are_checked_against_what_changed(tmp_path):
    workspace, goal = make_workspace(tmp_path)
    assert broken(goal.constraints, workspace) == []
    (workspace / "app.py").write_text("x = 2\n", encoding="utf-8")
    (workspace / "done.txt").write_text("yes\n", encoding="utf-8")
    assert broken(goal.constraints, workspace) == [
        "only_touch: app.py is not an allowed path"
    ]
    strict = Constraints(must_not_touch=["*.py"], max_changed_lines=2)
    assert broken(strict, workspace) == [
        "must_not_touch: app.py was changed",
        "max_changed_lines: 3 changed, limit 2",
    ]


def test_deleting_a_test_breaks_tests_must_not_shrink(tmp_path):
    workspace, goal = make_workspace(tmp_path)
    new = "def test_new():\n    assert True\n"
    (workspace / "tests" / "test_app.py").write_text(new, encoding="utf-8")
    assert broken(goal.constraints, workspace) == [
        "tests_must_not_shrink: test_old was removed"
    ]
    assert broken(Constraints(), workspace) == []


def test_the_report_lists_every_problem_and_asks_for_a_fix(tmp_path):
    workspace, goal = make_workspace(tmp_path)
    (workspace / "app.py").write_text("x = 2\n", encoding="utf-8")
    report = evaluate_goal(goal, workspace)
    assert not report.ok and len(report.failed) == 2
    lines = report.message.split("\n")
    assert lines[0] == "goal T-90 is not met:"
    assert lines[1].startswith("- evidence: the file says yes: exit code 1")
    assert "- constraint: only_touch: app.py" in report.message
    assert lines[-1] == REFUSAL


def test_a_goal_is_met_only_when_nothing_is_missing(tmp_path):
    workspace, goal = make_workspace(tmp_path)
    (workspace / "done.txt").write_text("yes\n", encoding="utf-8")
    report = evaluate_goal(goal, workspace)
    assert report.ok and report.failed == []
    assert report.message == "goal T-90 met: 2 checks passed"
    no_limits = Goal(id="G", end_state="x", evidence=goal.evidence)
    assert evaluate_goal(no_limits, workspace).ok
