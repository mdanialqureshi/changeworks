"""`changeworks replay`: each shipped script follows its exact path.

Every replay runs the real Lambda handlers, job code and state machine
definition against a local git repository, with no AWS and no network.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from changeworks.ops import cloudcheck
from changeworks.ops import history as hi
from changeworks.replay import script as scripts
from changeworks.replay.jobs import ReplayError
from changeworks.replay.runner import ReplayResult, replay
from changeworks.replay.world import ISSUE, REPO_ID, run_git
from changeworks.stages import MERGE, META, RECORD, item_pk

UP_TO_GATE1 = [
    "Start",
    "Intake",
    "Triaged",
    "Triage",
    "StoreTriage",
    "Intake",
    "Triaged",
    "Reserve",
    "Reserved",
    "Spec",
    "Specced",
    "Draft",
    "StoreDraft",
    "Spec",
    "Specced",
    "Gate1",
    "Gate1Said",
]
VERIFY_TO_ROUTE = [
    "Verify",
    "StoreVerify",
    "Verified",
    "Review",
    "Reviewed",
    "Publish",
    "Published",
    "CiWait",
    "CiSaid",
    "AutoOrGate",
    "Routed",
]
GATE2_TO_END = [
    "Gate2",
    "Gate2Said",
    "Merge",
    "Merged",
    "Done",
    "Record",
    "End",
]
IMPLEMENTED = ["Implement", "StoreImplement", "Implemented"]

PATHS = {
    "W-01": UP_TO_GATE1 + IMPLEMENTED + VERIFY_TO_ROUTE + GATE2_TO_END,
    "W-02": UP_TO_GATE1
    + IMPLEMENTED
    + ["TooManyThrottles", "CountThrottle", "WaitForReset"]
    + IMPLEMENTED
    + VERIFY_TO_ROUTE
    + GATE2_TO_END,
    "W-03": [
        "Start",
        "Intake",
        "Triaged",
        "Triage",
        "StoreTriage",
        "Intake",
        "Triaged",
        "AskedBefore",
        "CountAsk",
        "WaitInfo",
        "Intake",
        "Triaged",
        "Triage",
        "StoreTriage",
        "Intake",
        "Triaged",
        "Rejected",
        "Record",
        "End",
    ],
    "W-04": UP_TO_GATE1
    + IMPLEMENTED
    + ["Verify", "StoreVerify", "Verified", "HighRisk", "Record", "End"],
    "W-05": UP_TO_GATE1
    + IMPLEMENTED
    + VERIFY_TO_ROUTE
    + ["ReverifyRound", "CountReverify"]
    + VERIFY_TO_ROUTE
    + GATE2_TO_END,
    "W-06": UP_TO_GATE1
    + IMPLEMENTED
    + VERIFY_TO_ROUTE
    + ["Gate2", "Gate2Said", "Refused2", "Record", "End"],
}
PK = item_pk(REPO_ID, ISSUE)


def run(name: str, tmp_path: Path, **changes: object) -> ReplayResult:
    script = scripts.load(scripts.find(name))
    if changes:
        script = script.model_copy(update=changes)
    return replay(script, work=tmp_path / name, out=lambda line: None)


def test_every_script_is_tested() -> None:
    assert scripts.available() == sorted(PATHS)


@pytest.mark.parametrize("name", sorted(PATHS))
def test_script_follows_its_exact_path(name: str, tmp_path: Path) -> None:
    result = run(name, tmp_path)
    assert result.path == PATHS[name]
    assert result.ok, (result.stop, result.refusal)


def test_w01_merges_the_verified_change(tmp_path: Path) -> None:
    result = run("W-01", tmp_path)
    world = result.world
    usage = world.file_at("main", "docs/usage.md") or ""
    assert "Pass `--total 0` to print an empty invoice." in usage
    assert world.pr is not None and world.pr["merged"]
    merged = result.table.get(PK, MERGE)
    assert merged and merged["approved_by"] == "maintainer"
    assert result.table.get(PK, META)["status"] == "done"
    record = result.table.get("RUN#W-501-7-1", RECORD)
    assert record and record["stop"] == "merged"
    # Gate 1 asked once with the exact command; Gate 2 was a review
    assert any("/changeworks approve" in p for p in world.posted)
    assert [r["state"] for r in world.reviews] == ["APPROVED"]
    # the factory's own check run reported on the verified head
    assert world.check_runs and world.check_runs[-1][1] == "success"


def test_w01_prints_every_state_and_the_stop(tmp_path: Path) -> None:
    lines: list[str] = []
    script = scripts.load(scripts.find("W-01"))
    replay(script, work=tmp_path / "w", out=lines.append)
    assert lines[0] == f"replay W-01: {script.title}"
    assert lines[-1] == "stop: merged"
    assert lines[2] == "  started W-501-7-1"
    states = [line.split()[0] for line in lines[3:-1]]
    assert states == PATHS["W-01"]
    assert any("gate gate1: approved" in line for line in lines)


def test_w02_waits_for_the_reset_and_reruns_as_attempt_2(
    tmp_path: Path,
) -> None:
    result = run("W-02", tmp_path)
    [wait] = [v for v in result.visits if v.kind == "Wait"]
    # the reset (900 s after the run), seen by store one second later,
    # plus the minimum jitter
    assert wait.seconds == 900 - 1 + 30
    first = result.table.get("RUN#W-501-7-1", "ATTEMPT#1")
    second = result.table.get("RUN#W-501-7-1", "ATTEMPT#2")
    assert first["outcome"] == "throttled" and "patch" not in first
    assert second["outcome"] == "ok"
    assert "tests/test_average.py" in second["patch"]
    assert "def test_average_of_no_lines_is_zero" in (
        result.world.file_at("main", "tests/test_average.py") or ""
    )


def test_w03_asks_once_then_refuses_ambiguous(tmp_path: Path) -> None:
    result = run("W-03", tmp_path)
    assert result.stop == "rejected" and result.refusal == "R-AMBIGUOUS"
    asks = [p for p in result.world.posted if "needs a little more" in p]
    assert len(asks) == 1
    assert result.world.pr is None


def test_w04_refuses_the_protected_path_before_anything_runs(
    tmp_path: Path,
) -> None:
    result = run("W-04", tmp_path)
    assert result.stop == "R-HIGH-RISK"
    verify = result.table.get("RUN#W-501-7-1", "VERIFY#1#0")
    assert verify["outcome"] == "refused"
    # nothing was published and nothing reached main
    assert result.world.pr is None
    assert "push" not in (
        result.world.file_at("main", ".github/workflows/ci.yml") or ""
    )


def test_w05_verifies_again_on_the_moved_base(tmp_path: Path) -> None:
    result = run("W-05", tmp_path)
    world = result.world
    first = result.table.get("RUN#W-501-7-1", "VERIFY#1#0")
    second = result.table.get("RUN#W-501-7-1", "VERIFY#1#1")
    assert first["base_sha"] != second["base_sha"]
    assert first["outcome"] == second["outcome"] == "pass"
    # the merge holds both the factory's change and the one that landed
    assert "--total 0" in (world.file_at("main", "docs/usage.md") or "")
    assert "landed first" in (world.file_at("main", "docs/changelog.md") or "")
    parents = run_git(world.repo, "log", "--format=%s", "main").decode()
    assert parents.splitlines()[1] == "Another change"


def test_replay_is_deterministic(tmp_path: Path) -> None:
    first: list[str] = []
    second: list[str] = []
    script = scripts.load(scripts.find("W-05"))
    replay(script, work=tmp_path / "a", out=first.append)
    replay(script, work=tmp_path / "b", out=second.append)
    assert first == second


def test_gate_timeout_ends_the_item_cleanly(tmp_path: Path) -> None:
    result = run("W-01", tmp_path, gate1=["timeout"])
    assert result.path[-4:] == ["Gate1", "TimedOut", "Record", "End"]
    assert result.stop == "approval_timeout"


def test_gate2_refusal_stops_without_merging(tmp_path: Path) -> None:
    result = run("W-01", tmp_path, gate2=["refuse"])
    assert result.stop == "refused_at_gate2"
    assert result.world.pr is not None and not result.world.pr["merged"]


def test_a_person_push_at_gate2_verifies_the_new_head_again(
    tmp_path: Path,
) -> None:
    script = scripts.load(scripts.find("W-01"))
    result = run(
        "W-01",
        tmp_path,
        gate2=["push", "approve"],
        ci=script.ci * 2,
        verify=script.verify * 2,
        review=script.review * 2,
    )
    assert "ReverifyRound" in result.path
    assert result.stop == "merged"


def test_an_issue_edit_at_gate1_redrafts_the_spec(tmp_path: Path) -> None:
    script = scripts.load(scripts.find("W-01"))
    result = run(
        "W-01", tmp_path, gate1=["edit", "approve"], draft=script.draft * 2
    )
    assert result.path[17:21] == ["CountDraft", "NextDraft", "Spec", "Specced"]
    assert result.stop == "merged"


def test_a_script_that_runs_out_says_what_it_lacked(tmp_path: Path) -> None:
    with pytest.raises(ReplayError, match="no gate2 answer #1"):
        run("W-01", tmp_path, gate2=[])


def test_scripts_refuse_unknown_keys() -> None:
    with pytest.raises(ValueError):
        scripts.Script.model_validate(
            {
                "id": "W-09",
                "title": "x",
                "expect": "merged",
                "issue": {"title": "t", "body": "b"},
                "gate3": ["approve"],
            }
        )


def test_find_names_the_known_scripts() -> None:
    with pytest.raises(FileNotFoundError, match="W-01"):
        scripts.find("W-99")


def test_bench_mode_records_the_would_merge_and_leaves_main(
    tmp_path: Path,
) -> None:
    script = scripts.load(scripts.find("W-01"))
    models = {
        "default": "claude-haiku-5-5",
        "route": "plan",
        "bench_repos": [REPO_ID],
    }
    result = replay(
        script.model_copy(update={"gate2": []}),
        work=tmp_path / "bench",
        out=lambda line: None,
        models=models,
    )
    assert result.path[-7:] == [
        "AutoOrGate",
        "Routed",
        "Merge",
        "Merged",
        "Done",
        "Record",
        "End",
    ]
    assert "Gate2" not in result.path
    merged = result.table.get(PK, MERGE)
    assert merged["would_merge"] and merged["sha"] is None
    assert merged["would_route"] == "gate2"  # docs not earned yet
    record = result.table.get("RUN#W-501-7-1", RECORD)
    assert record["would_merge"] is True
    # nothing merged, main untouched, no autonomy evidence written
    world = result.world
    assert world.pr is not None and not world.pr["merged"]
    assert "--total 0" not in (world.file_at("main", "docs/usage.md") or "")
    assert not [
        row
        for row in result.table.scan()
        if row["pk"] == f"REPO#{REPO_ID}" and row["sk"].startswith("MERGE#")
    ]


# --- W-06: cloud-check's fixture through the workflow's scripted mode -------


def test_w06_is_cloud_checks_issue_and_passes_its_judge(
    tmp_path: Path,
) -> None:
    script = scripts.load(scripts.find("W-06"))
    assert script.issue.title == cloudcheck.FIXTURE_TITLE
    assert script.issue.body == cloudcheck.FIXTURE_BODY
    result = run("W-06", tmp_path)
    # every state cloud-check expects, and the record it judges
    assert cloudcheck.missing_stages(result.path) == []
    record = result.table.get("RUN#W-501-7-1", RECORD)
    assert cloudcheck.record_problems(record) == []
    assert record["engines"] == ["scripted"]
    # nothing merged; the draft PR carries the recorded fixture's page
    world = result.world
    assert world.pr is not None and not world.pr["merged"]
    assert world.file_at("main", "docs/cloud-check.md") is None


def test_w06_records_every_model_step_as_scripted_and_unpaid(
    tmp_path: Path,
) -> None:
    result = run("W-06", tmp_path)
    run_pk = "RUN#W-501-7-1"
    rows = {
        row["sk"]: row for row in result.table.scan() if row["pk"] == run_pk
    }
    for sk in ("TRIAGE#0", "DRAFT#0", "ATTEMPT#1", "REVIEW#1#0"):
        assert rows[sk]["engine"] == "scripted", sk
    attempt = rows["ATTEMPT#1"]
    assert attempt["paid_usd"] == 0
    assert attempt["usage"]["output_tokens"] == 0
    assert "docs/cloud-check.md" in attempt["patch"]
    assert attempt["claude"]["engine"] == "scripted"
    # history labels the run script, never live
    events, labels = hi.export(result.table.scan())
    assert events and {e.route for e in events} == {"script"}
    assert labels[0]["engines"] == ["scripted"]
    assert labels[0]["paid_usd"] == "0"


def test_the_live_replays_stay_labelled_claude_code(tmp_path: Path) -> None:
    result = run("W-01", tmp_path)
    attempt = result.table.get("RUN#W-501-7-1", "ATTEMPT#1")
    assert attempt["engine"] == "claude-code"
    events, _ = hi.export(result.table.scan())
    assert {e.route for e in events} == {"live"}


def test_a_scripted_script_lists_no_model_answers() -> None:
    script = scripts.load(scripts.find("W-06"))
    data = script.model_dump()
    data["review"] = [{"summary": "x", "findings": []}]
    with pytest.raises(ValueError, match="recorded fixture"):
        scripts.Script.model_validate(data)
