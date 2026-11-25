"""Day 14: runners.

The command runner is tried here only with this Python printing a line
or writing one file. No test starts a coding agent or needs a key.
"""

import sys

import pytest

from changeworks.core.harness.config import Settings
from changeworks.core.harness.model import Call, ScriptedModel, Turn
from changeworks.core.harness.runner import (
    CommandRunner,
    HarnessRunner,
    Runner,
    RunReport,
)
from changeworks.core.harness.session import read_session

WRITE = Call(
    id="c1", name="write_file", args={"path": "b.txt", "content": "b"}
)
SCRIPT = [Turn(text="Writing.", calls=[WRITE]), Turn(text="Wrote b.txt.")]
FAKE_AGENT = (
    "import sys; task = sys.stdin.read(); "
    "open('seen.txt', 'w').write(task); print('I read the task.')"
)


def python(code: str) -> str:
    """A command line that runs a little Python: the stand-in for an agent."""
    return f'{sys.executable} -c "{code}"'


def test_the_harness_runner_works_in_the_workspace_it_is_given(tmp_path):
    workspace, folder = tmp_path / "checkout", tmp_path / "log"
    workspace.mkdir()
    runner = HarnessRunner(ScriptedModel(list(SCRIPT)), Settings(), folder)
    report = runner.run("Write b.txt", workspace)
    assert (workspace / "b.txt").read_text() == "b"
    assert report == RunReport(
        runner="harness",
        live=False,
        status="completed_unverified",
        reason="the model said it was done; nothing checked that",
        final_text="Wrote b.txt.",
    )


def test_the_harness_runner_keeps_a_session_log_outside_the_workspace(
    tmp_path,
):
    workspace, folder = tmp_path / "checkout", tmp_path / "log"
    workspace.mkdir()
    runner = HarnessRunner(ScriptedModel(list(SCRIPT)), Settings(), folder)
    runner.run("Write b.txt", workspace)
    kinds = [event["kind"] for event in read_session(folder / "session.jsonl")]
    assert kinds[0] == "run_started" and kinds[-1] == "run_finished"
    assert sorted(path.name for path in workspace.iterdir()) == ["b.txt"]


def test_a_command_runner_does_nothing_until_it_is_made_live(tmp_path):
    runner = CommandRunner(python(FAKE_AGENT))
    with pytest.raises(PermissionError, match="live=True"):
        runner.run("Add a billing category", tmp_path)
    assert list(tmp_path.iterdir()) == []


def test_a_command_gets_the_task_on_stdin_and_works_in_the_workspace(
    tmp_path,
):
    runner = CommandRunner(python(FAKE_AGENT), live=True)
    report = runner.run("Add a billing category", tmp_path)
    assert (tmp_path / "seen.txt").read_text() == "Add a billing category"
    assert report.live and report.final_text == "I read the task."
    assert report.status == "completed_unverified"  # nothing checked it
    assert report.reason.endswith("ended with exit code 0")


def test_a_command_that_fails_or_never_ends_is_reported_not_raised(tmp_path):
    failing = CommandRunner(python("raise SystemExit(3)"), live=True)
    report = failing.run("task", tmp_path)
    assert (report.status, report.final_text) == ("failed", "")
    assert report.reason.endswith("ended with exit code 3")
    slow = python("import time; time.sleep(30)")
    report = CommandRunner(slow, live=True, timeout=0.2).run("task", tmp_path)
    assert report.status == "timeout"
    assert report.reason == "no end after 0.2 seconds"


def test_both_runners_fit_the_same_interface(tmp_path):
    runners: list[Runner] = [
        HarnessRunner(ScriptedModel(list(SCRIPT)), Settings(), tmp_path / "a"),
        CommandRunner(python("print('ok')"), live=True),
    ]
    (tmp_path / "w").mkdir()
    reports = [runner.run("task", tmp_path / "w") for runner in runners]
    assert reports[0].runner == "harness"
    assert [report.live for report in reports] == [False, True]
