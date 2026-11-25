import pytest
from pydantic import ValidationError

from changeworks.core.harness.judge import (
    OBJECTION,
    Criterion,
    Finding,
    RecordedJudge,
    Rubric,
    Verdict,
    judge_packet,
    load_rubric,
    objections,
    second_opinion,
)
from changeworks.core.harness.repo import snapshot

RUBRIC = Rubric(
    id="small",
    criteria=[
        Criterion(id="tests", question="Is the new behavior tested?"),
        Criterion(id="scope", question="Is every changed line needed?"),
    ],
)
DIFF = "diff --git a/app.py b/app.py\n-x = 1\n+x = 2\n"


def verdict(files: list[str], **answers: bool) -> Verdict:
    findings = [
        Finding(criterion=name, passed=passed, why=f"{name} looked at")
        for name, passed in answers.items()
    ]
    return Verdict(findings=findings, files=files)


def test_a_rubric_file_is_read_and_a_misspelled_key_is_refused(tmp_path):
    text = 'id = "r"\n[[criteria]]\nid = "tests"\nquestion = "Tested?"\n'
    path = tmp_path / "rubric.toml"
    path.write_text(text, encoding="utf-8")
    assert load_rubric(path).criteria[0].question == "Tested?"
    path.write_text(text.replace("question", "qestion"), encoding="utf-8")
    with pytest.raises(ValidationError):
        load_rubric(path)


def test_the_packet_is_the_rubric_the_task_the_diff_and_the_checks():
    request = judge_packet(RUBRIC, "Make x two.", DIFF, "checks passed")
    assert "- tests: Is the new behavior tested?" in request.system
    assert request.tools == []  # a judge reads; it cannot act
    assert [message["role"] for message in request.messages] == ["user"]
    content = request.messages[0]["content"]
    assert content.startswith("<task>\nMake x two.\n</task>\n\n<diff>\ndiff ")
    assert content.endswith("<check_results>\nchecks passed\n</check_results>")


def test_code_decides_and_a_missing_answer_is_a_fail():
    assert objections(RUBRIC, verdict([], tests=True, scope=True)) == []
    assert objections(RUBRIC, verdict([], tests=True, scope=False)) == [
        "scope: scope looked at"
    ]
    assert objections(RUBRIC, verdict([], tests=True)) == [
        "scope: the judge gave no answer"
    ]


def test_a_recorded_judge_plays_back_in_order_and_keeps_what_it_saw():
    first = verdict(["app.py"], tests=False, scope=True)
    second = verdict(["app.py"], tests=True, scope=True)
    judge = RecordedJudge(RUBRIC, [first, second])
    request = judge_packet(RUBRIC, "Make x two.", DIFF, "checks passed")
    assert judge.judge(request) == first
    assert judge.judge(request) == second
    assert judge.judge(request) == Verdict()  # the recording has run out
    assert judge.requests == [request] * 3


def test_a_verdict_recorded_for_other_files_is_not_played_back():
    judge = RecordedJudge(RUBRIC, [verdict(["other.py"], tests=True)])
    request = judge_packet(RUBRIC, "Make x two.", DIFF, "checks passed")
    assert judge.judge(request) == Verdict()


def test_second_opinion_shows_the_judge_the_real_change(tmp_path):
    (tmp_path / "app.py").write_text("x = 1\n", encoding="utf-8")
    snapshot(tmp_path)
    (tmp_path / "app.py").write_text("x = 2\n", encoding="utf-8")
    recorded = [
        verdict(["app.py"], tests=False, scope=True),
        verdict(["app.py"], tests=True, scope=True),
    ]
    judge = RecordedJudge(RUBRIC, recorded)
    logged, result = second_opinion(judge, "Make x two.", tmp_path, "ok")
    assert logged["shown"] == judge.requests[0].messages[0]["content"]
    assert "+x = 2" in logged["shown"] and logged["files"] == ["app.py"]
    assert not result.ok and not logged["findings"][0]["passed"]
    lines = result.message.split("\n")
    assert lines == [
        "the judge objects:",
        "- tests: tests looked at",
        OBJECTION,
    ]
    result = second_opinion(judge, "Make x two.", tmp_path, "ok")[1]
    assert result.ok
    assert result.message == "ok; the judge passed every rubric row"
