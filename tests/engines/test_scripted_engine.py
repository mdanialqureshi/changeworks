"""The scripted engine replays a recorded result and patch, at $0.

These tests run the local ``git apply`` on a temporary folder; nothing
touches the network.
"""

import json
import shutil
import subprocess
from decimal import Decimal

import pytest
from pydantic import ValidationError

from changeworks.engines.scripted import ScriptedEngine
from changeworks.state.ledger import Route
from changeworks.state.runs import Usage

PATCH = """\
--- a/totals.py
+++ b/totals.py
@@ -1,2 +1,2 @@
 def total(lines):
-    return sum(l.amount for l in lines)
+    return sum((l.amount for l in lines), 0)
"""
ORIGINAL = "def total(lines):\n    return sum(l.amount for l in lines)\n"

needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="no git")


def recorded(tmp_path, **fields):
    data = {"status": "done", "final_text": "replayed"}
    data.update(fields)
    path = tmp_path / "result.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def patch_file(tmp_path, text=PATCH):
    path = tmp_path / "change.patch"
    path.write_text(text, encoding="utf-8")
    return path


def test_a_recorded_result_is_replayed_with_the_jobs_labels(
    make_job, tmp_path
):
    job = make_job()
    path = recorded(
        tmp_path,
        usage={"input_tokens": 5, "output_tokens": 7},
        list_usd="0.000010",
        turns=3,
    )
    result = ScriptedEngine(path).run(job)
    assert result.engine == "scripted"
    assert result.status == "done"
    assert result.model == job.model
    assert result.route is Route.API
    assert result.spec_hash == job.spec_hash
    assert result.usage == Usage(input_tokens=5, output_tokens=7)
    assert result.list_usd == Decimal("0.000010")
    assert result.turns == 3
    assert result.transcript_path == str(path)


def test_a_replay_costs_nothing_unless_recorded(make_job, tmp_path):
    result = ScriptedEngine(recorded(tmp_path)).run(make_job())
    assert result.list_usd == 0
    assert result.usage == Usage()


def test_a_recorded_throttle_keeps_its_reset(make_job, tmp_path):
    path = recorded(
        tmp_path, status="throttled", reset_at="2026-11-25T18:00:00Z"
    )
    result = ScriptedEngine(path).run(make_job())
    assert result.status == "throttled"
    assert result.reset_at.isoformat() == "2026-11-25T18:00:00+00:00"


def test_an_unknown_key_in_the_recording_is_refused(make_job, tmp_path):
    path = recorded(tmp_path, stauts="failed")
    with pytest.raises(ValidationError):
        ScriptedEngine(path).run(make_job())


def test_a_recording_cannot_name_another_engine(make_job, tmp_path):
    path = recorded(tmp_path, engine="claude-code")
    with pytest.raises(ValidationError):
        ScriptedEngine(path).run(make_job())


@needs_git
def test_the_recorded_patch_is_applied_to_the_workspace(make_job, tmp_path):
    job = make_job()
    (job.workspace / "totals.py").write_text(ORIGINAL, encoding="utf-8")
    engine = ScriptedEngine(recorded(tmp_path), patch_file(tmp_path))
    result = engine.run(job)
    assert result.status == "done"
    changed = (job.workspace / "totals.py").read_text(encoding="utf-8")
    assert "sum((l.amount for l in lines), 0)" in changed


@needs_git
def test_a_patch_that_does_not_apply_fails_and_changes_nothing(
    make_job, tmp_path
):
    job = make_job()
    other = "def total(lines):\n    return 0\n"
    (job.workspace / "totals.py").write_text(other, encoding="utf-8")
    engine = ScriptedEngine(recorded(tmp_path), patch_file(tmp_path))
    result = engine.run(job)
    assert result.status == "failed"
    assert result.error_code == "patch_failed"
    assert (job.workspace / "totals.py").read_text(encoding="utf-8") == other


def test_a_non_done_replay_leaves_the_workspace_alone(make_job, tmp_path):
    calls = []

    def runner(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    path = recorded(tmp_path, status="throttled")
    engine = ScriptedEngine(path, patch_file(tmp_path), runner=runner)
    assert engine.run(make_job()).status == "throttled"
    assert calls == []


def test_the_patch_is_checked_before_it_is_applied(make_job, tmp_path):
    calls = []

    def runner(argv, **kwargs):
        calls.append((argv, kwargs["cwd"]))
        return subprocess.CompletedProcess(argv, 0, "", "")

    job = make_job()
    engine = ScriptedEngine(
        recorded(tmp_path), patch_file(tmp_path), runner=runner
    )
    engine.run(job)
    assert [argv[:3] for argv, _ in calls] == [
        ["git", "apply", "--check"],
        ["git", "apply", str(patch_file(tmp_path).resolve())],
    ]
    assert all(cwd == job.workspace for _, cwd in calls)


def test_a_failed_check_never_applies(make_job, tmp_path):
    calls = []

    def runner(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 1, "", "error: corrupt patch")

    engine = ScriptedEngine(
        recorded(tmp_path), patch_file(tmp_path), runner=runner
    )
    result = engine.run(make_job())
    assert len(calls) == 1
    assert "corrupt patch" in result.reason
