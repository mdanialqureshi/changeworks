"""Day 30: a person in a model's place and in a runner's place."""

import pytest

from changeworks.core.factory.manual import Asked, ManualRunner, Waiting
from changeworks.core.harness.judge import Criterion, Rubric
from changeworks.core.harness.model import Request
from changeworks.core.harness.repo import snapshot

ASKED = Request("You sort one request.", [], [{"role": "user",
                                               "content": "<r>hi</r>"}])  # fmt: skip
RUBRIC = Rubric(id="r", criteria=[Criterion(id="tests", question="Q?")])


def files(tmp_path, rubric=None) -> Asked:
    return Asked(tmp_path / "asks/W-01-x.txt", tmp_path / "ans/W-01-x.json",
                 rubric)  # fmt: skip


def test_without_an_answer_the_question_is_written_and_nothing_returns(
    tmp_path,
):
    person = files(tmp_path)
    with pytest.raises(Waiting, match="asked: .*W-01-x.txt; answer in"):
        person.complete(ASKED)
    written = (tmp_path / "asks/W-01-x.txt").read_text()
    assert written == "You sort one request.\n\n<r>hi</r>\n"


def test_the_answer_comes_back_as_a_model_turn_word_for_word(tmp_path):
    person = files(tmp_path)
    (tmp_path / "ans").mkdir()
    (tmp_path / "ans/W-01-x.json").write_text('{"title": "x"}\n')
    assert person.complete(ASKED).text == '{"title": "x"}\n'
    assert person.complete(ASKED).calls == []  # a person gets no tools
    assert not (tmp_path / "asks").exists()  # nothing asked twice


def test_a_review_answer_is_a_verdict_or_an_error_that_names_the_file(
    tmp_path,
):
    person = files(tmp_path, RUBRIC)
    (tmp_path / "ans").mkdir()
    answer = tmp_path / "ans/W-01-x.json"
    answer.write_text(
        '{"findings": [{"criterion": "tests", "passed": true, "why": "A."}]}'
    )
    assert person.judge(ASKED).findings[0].passed
    answer.write_text(
        '{"findings": [{"criterion": "tests", "passed": "maybe", "why": ""}]}'
    )
    with pytest.raises(ValueError, match="W-01-x.json: findings.0.passed: "):
        person.judge(ASKED)


def test_a_person_who_changed_nothing_is_asked_never_reported_done(
    tmp_path,
):
    (tmp_path / "repo").mkdir()
    (tmp_path / "repo/a.txt").write_text("a\n")
    snapshot(tmp_path / "repo")
    runner = ManualRunner(tmp_path / "asks/W-01-implement.txt")
    with pytest.raises(Waiting, match="change the files in"):
        runner.run("# The task\n", tmp_path / "repo")
    assert (tmp_path / "asks/W-01-implement.txt").read_text() == "# The task\n"
    (tmp_path / "repo/a.txt").write_text("b\n")
    report = runner.run("# The task\n", tmp_path / "repo")
    assert (report.runner, report.live) == ("manual", False)
    assert report.status == "completed_unverified"  # a claim: checks follow
