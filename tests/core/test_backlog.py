import json

import pytest
from pydantic import ValidationError

from changeworks.core.harness.backlog import (
    Backlog,
    handoff,
    load_backlog,
    progress_file,
    read_progress,
    run_backlog,
)
from changeworks.core.harness.loop import Status, start_run
from changeworks.core.harness.repo import history

THREE = {
    "id": "demo",
    "items": [
        {"id": "B1", "title": "first", "task": "T-01"},
        {"id": "B2", "title": "second", "task": "T-02"},
        {"id": "B3", "title": "third", "task": "T-03"},
    ],
}


def make(tmp_path, endings=None):
    """A backlog, a runs folder, and a run_item that plays `endings`.

    The stand-in for a session writes one file named after its item and
    ends with the given status (default: completed; None: it "dies").
    """
    seed = tmp_path / "seed"
    seed.mkdir(exist_ok=True)
    (seed / "app.py").write_text("x = 1\n", encoding="utf-8")
    runs, sessions = tmp_path / "runs", []

    def run_item(item, base, told):
        run = start_run(tmp_path, runs, base)
        sessions.append((item.id, base, told))
        (run.workspace / f"{item.id}.txt").write_text("work\n")
        status = (endings or {}).get(item.id, Status.COMPLETED)
        if status is not None:
            run.finish(status, f"{item.id} ended {status}")
        return run

    return Backlog.model_validate(THREE), runs, run_item, sessions


def test_a_backlog_file_is_read_and_a_misspelled_key_is_refused(tmp_path):
    path = tmp_path / "demo.json"
    path.write_text(json.dumps(THREE), encoding="utf-8")
    backlog = load_backlog(path)
    assert [item.id for item in backlog.items] == ["B1", "B2", "B3"]
    assert backlog.items[0].variant == "good"
    path.write_text(json.dumps(THREE).replace("title", "titel"))
    with pytest.raises(ValidationError):
        load_backlog(path)


def test_each_item_gets_a_fresh_run_that_starts_from_the_last_commit(
    tmp_path,
):
    backlog, runs, run_item, sessions = make(tmp_path)
    entries = run_backlog(backlog, runs, run_item)
    assert [entry["status"] for entry in entries] == ["done"] * 3
    assert [entry["run"] for entry in entries] == [
        "run-0001",
        "run-0002",
        "run-0003",
    ]
    bases = [base for _, base, _ in sessions]
    assert bases == [None, runs / "run-0001/workspace", bases[2]]
    assert bases[2] == runs / "run-0002/workspace"
    last = runs / "run-0003" / "workspace"
    assert history(last) == ["seed", "B1: first", "B2: second", "B3: third"]
    assert (last / "B1.txt").exists() and (last / "B2.txt").exists()


def test_the_progress_file_is_the_memory_a_second_call_goes_on_from_it(
    tmp_path,
):
    backlog, runs, run_item, _ = make(tmp_path)
    first = run_backlog(backlog, runs, run_item, max_items=1)
    assert [entry["id"] for entry in first] == ["B1"]
    path = progress_file(runs, backlog)
    assert json.loads(path.read_text())["entries"] == first
    assert not path.with_suffix(".tmp").exists()
    backlog, runs, run_item, sessions = make(tmp_path)  # a new process
    entries = run_backlog(backlog, runs, run_item)
    assert [name for name, _, _ in sessions] == ["B2", "B3"]
    assert sessions[0][1] == runs / "run-0001" / "workspace"
    assert [entry["id"] for entry in entries] == ["B1", "B2", "B3"]
    assert read_progress(path) == entries


def test_an_item_that_does_not_complete_leaves_no_commit_behind(tmp_path):
    endings = {"B2": Status.CHECKS_FAILING}
    backlog, runs, run_item, sessions = make(tmp_path, endings)
    entries = run_backlog(backlog, runs, run_item)
    assert [entry["status"] for entry in entries] == ["done", "failed", "done"]
    assert entries[1]["reason"] == "B2 ended checks_failing"
    assert sessions[2][1] == runs / "run-0001" / "workspace"
    last = runs / "run-0003" / "workspace"
    assert history(last) == ["seed", "B1: first", "B3: third"]
    assert not (last / "B2.txt").exists()


def test_an_item_that_needs_a_person_is_parked_and_the_loop_goes_on(
    tmp_path,
):
    endings = {"B1": Status.NEEDS_HUMAN}
    backlog, runs, run_item, sessions = make(tmp_path, endings)
    entries = run_backlog(backlog, runs, run_item)
    assert [entry["status"] for entry in entries] == [
        "blocked",
        "done",
        "done",
    ]
    assert sessions[1][1] is None  # nothing committed yet: the seed again
    assert "- B1 blocked: first" in sessions[1][2]
    entries = run_backlog(backlog, runs, run_item)  # parked, not retried
    assert len(sessions) == 3 and len(entries) == 3


def test_a_session_that_dies_writes_nothing_and_its_item_runs_again(
    tmp_path,
):
    backlog, runs, run_item, _ = make(tmp_path, {"B2": None})
    entries = run_backlog(backlog, runs, run_item)
    assert [entry["id"] for entry in entries] == ["B1"]  # B3 never started
    assert len(read_progress(progress_file(runs, backlog))) == 1
    backlog, runs, run_item, sessions = make(tmp_path)
    entries = run_backlog(backlog, runs, run_item)
    assert [name for name, _, _ in sessions] == ["B2", "B3"]
    assert [entry["run"] for entry in entries] == [
        "run-0001",
        "run-0003",
        "run-0004",
    ]
    assert history(runs / "run-0004" / "workspace")[-2:] == [
        "B2: second",
        "B3: third",
    ]


def test_an_item_is_written_down_only_after_its_commit(tmp_path, monkeypatch):
    """Day 17: a lesson writer swapped the two steps and no test failed.

    Killed between them, the item must run again. It must not be `done`
    in the progress file with no commit behind it.
    """
    backlog, runs, run_item, _ = make(tmp_path)

    def killed(workspace, message):
        raise KeyboardInterrupt

    monkeypatch.setattr("changeworks.core.harness.backlog.snapshot", killed)
    with pytest.raises(KeyboardInterrupt):
        run_backlog(backlog, runs, run_item)
    assert read_progress(progress_file(runs, backlog)) == []


def test_the_handoff_tells_a_session_what_the_ones_before_it_left(tmp_path):
    backlog, _, _, _ = make(tmp_path)
    first = handoff(backlog, [], backlog.items[0])
    assert "(demo, item 1 of 3)" in first
    assert "- nothing yet: you are the first" in first
    entries = [
        {"id": "B1", "title": "first", "status": "done"},
        {"id": "B2", "title": "second", "status": "blocked"},
    ]
    third = handoff(backlog, entries, backlog.items[2])
    assert "(demo, item 3 of 3)" in third
    assert "- B1 done: first\n- B2 blocked: second\n" in third
    assert third.endswith("Do only the task below.\n\n")
