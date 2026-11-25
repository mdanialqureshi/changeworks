"""Day 20: the reviewer's context is built by code from two commits."""

from pathlib import Path

import pytest

from changeworks.core.factory.review import review, review_request
from changeworks.core.factory.spec import Spec
from changeworks.core.factory.verify import EvidencePacket
from changeworks.core.harness.goal import Check, Constraints
from changeworks.core.harness.judge import (
    Criterion,
    Finding,
    RecordedJudge,
    Rubric,
    Verdict,
)
from changeworks.core.harness.repo import git, snapshot

RUBRIC = Rubric(
    id="two-rows",
    criteria=[
        Criterion(id="tests", question="Would a test fail without it?"),
        Criterion(id="scope", question="Is every changed line needed?"),
    ],
)
SPEC = Spec(
    title="Say yes",
    end_state="done.txt says yes.",
    acceptance=["done.txt says yes."],
    out_of_scope=["Every other file."],
    evidence=[Check(name="it says yes", command="grep -c yes done.txt")],
    constraints=Constraints(only_touch=["done.txt"], max_changed_lines=5),
)
YES = [
    Finding(criterion="tests", passed=True, why="A test covers it."),
    Finding(criterion="scope", passed=True, why="One line."),
]


def make_change(tmp_path) -> tuple[Path, EvidencePacket]:
    """Two commits in a repository, and a packet whose checks all hold."""
    repo = tmp_path / "practice"
    repo.mkdir()
    (repo / "done.txt").write_text("no\n", encoding="utf-8")
    snapshot(repo)
    old = git(repo, "rev-parse", "HEAD").strip()
    (repo / "done.txt").write_text("yes\n", encoding="utf-8")
    snapshot(repo, "W-01: say yes")
    packet = EvidencePacket(
        item="W-01",
        spec_sha256="abc",
        base_commit=old,
        head_commit=git(repo, "rev-parse", "HEAD").strip(),
        checks=[("evidence: it says yes", ""), ("constraints: all hold", "")],
    )
    return repo, packet


def judge(findings: list[Finding], files: list[str]) -> RecordedJudge:
    return RecordedJudge(RUBRIC, [Verdict(findings=findings, files=files)])


def test_the_reviewer_is_shown_the_spec_the_diff_and_the_check_results(
    tmp_path,
):
    repo, packet = make_change(tmp_path)
    request = review_request(judge(YES, ["done.txt"]), SPEC, repo, packet)
    shown = request.messages[0]["content"]
    assert "<task>\n# Say yes\n\nEnd state: done.txt says yes." in shown
    assert "<diff>\ndiff --git a/done.txt b/done.txt" in shown
    assert "-no\n+yes\n</diff>" in shown
    assert (
        "<check_results>\nevidence: it says yes: ok\n"
        "constraints: all hold: ok\n</check_results>" in shown
    )
    assert "- tests: Would a test fail without it?" in request.system


def test_the_reviewer_gets_no_tools_and_one_message(tmp_path):
    repo, packet = make_change(tmp_path)
    request = review_request(judge(YES, ["done.txt"]), SPEC, repo, packet)
    assert request.tools == []
    assert [one["role"] for one in request.messages] == ["user"]


def test_the_diff_is_between_the_packets_commits_whatever_came_later(
    tmp_path,
):
    repo, packet = make_change(tmp_path)
    (repo / "done.txt").write_text("yes\nand more\n", encoding="utf-8")
    snapshot(repo, "a later commit")
    request = review_request(judge(YES, ["done.txt"]), SPEC, repo, packet)
    assert "and more" not in request.messages[0]["content"]


def test_no_objection_gives_an_empty_list_and_a_green_packet(tmp_path):
    repo, packet = make_change(tmp_path)
    after = review(judge(YES, ["done.txt"]), SPEC, repo, packet)
    assert after.review == [] and after.green
    assert packet.review is None  # the packet handed in is not changed


def test_an_objection_is_kept_in_the_packet_and_the_packet_is_not_green(
    tmp_path,
):
    repo, packet = make_change(tmp_path)
    no = Finding(criterion="tests", passed=False, why="No test covers it.")
    after = review(judge([no, YES[1]], ["done.txt"]), SPEC, repo, packet)
    assert after.review == ["tests: No test covers it."]
    assert not after.green and not after.failed


def test_a_reviewer_that_does_not_answer_a_row_objects_to_it(tmp_path):
    repo, packet = make_change(tmp_path)
    after = review(judge(YES[:1], ["done.txt"]), SPEC, repo, packet)
    assert after.review == ["scope: the judge gave no answer"]


def test_an_answer_written_for_other_files_is_not_used(tmp_path):
    repo, packet = make_change(tmp_path)
    after = review(judge(YES, ["other.txt"]), SPEC, repo, packet)
    assert after.review == [
        "tests: the judge gave no answer",
        "scope: the judge gave no answer",
    ]


def test_a_change_that_fails_a_check_is_not_reviewed(tmp_path):
    repo, packet = make_change(tmp_path)
    bad = packet.model_copy(
        update={"checks": [("evidence: it says yes", "exit code 1")]}
    )
    one = judge(YES, ["done.txt"])
    with pytest.raises(ValueError, match="fails a check is not reviewed"):
        review(one, SPEC, repo, bad)
    assert one.requests == []  # nobody was asked
