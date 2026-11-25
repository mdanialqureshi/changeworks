"""Day 24: `factory score`, on the gate's small kit and a label list.

Two runs: W-01/good+release merges, W-01/almost stops at verify. The kit
gets a run rubric and written verdicts for versions 1 and 2, as the real
kit has; version 1 trusts the run's end, version 2 does not.
"""

import json

import pytest
from test_factory_bench import make_bench_kit, table

from changeworks.core.factory.cli import main

SPEC = {"spec": "approve"}
LABEL_LIST = [
    {"name": "W-01/good+release", "item": "W-01", "variant": "good",
     "people": SPEC | {"release": "approve"}},
    {"name": "W-01/almost", "item": "W-01", "variant": "almost",
     "people": SPEC},
]  # fmt: skip
RUBRIC = """\
id = "run-quality"
version = 1
question = "Did this run end as it should have?"

[[criteria]]
id = "end"
question = "Does the run say it is done?"
"""
REFERENCE = '"W-01/good+release" = false\n"W-01/almost" = true\n'


def said(passed: bool, why: str) -> dict:
    return {"findings": [{"criterion": "end", "passed": passed, "why": why}]}


VERDICTS = {
    1: {"W-01/good+release": said(True, "It merged."),
        "W-01/almost": said(False, "It stopped at verify.")},
    2: {"W-01/good+release": said(False, "done.txt says yes, not no."),
        "W-01/almost": said(True, "The holdout failed, rightly.")},
}  # fmt: skip


def make_label_kit(tmp_path, monkeypatch, capsys, verdicts=VERDICTS):
    """The bench's kit, a label list, a run rubric and written verdicts."""
    make_bench_kit(tmp_path, monkeypatch, capsys)
    kit = tmp_path / "kit"
    rows = {"about": "two runs", "runs": LABEL_LIST}
    (kit / "bench/factory-label.json").write_text(json.dumps(rows))
    (kit / "rubrics/run-quality.toml").write_text(RUBRIC)
    (kit / "labels").mkdir()
    (kit / "labels/reference.toml").write_text(REFERENCE)
    for version, found in verdicts.items():
        table = {"rubric": "run-quality", "verdicts": found}
        path = kit / f"labels/judge-v{version}.json"
        path.write_text(json.dumps(table))
    (tmp_path / "rubrics").mkdir(exist_ok=True)
    (tmp_path / "rubrics/run-quality.toml").write_text(RUBRIC)
    assert main(["bench", "--list", "label"]) == 0
    return capsys.readouterr().out


def label(tmp_path, text: str) -> None:
    (tmp_path / "labels").mkdir(exist_ok=True)
    (tmp_path / "labels/mine.toml").write_text(text)


def test_a_list_to_label_yourself_shows_no_label(
    tmp_path, monkeypatch, capsys
):
    out = make_label_kit(tmp_path, monkeypatch, capsys)
    assert table(out)[:4] == [
        "bench label: 2 runs",
        "run ended",
        "W-01/good+release ship: merged",
        "W-01/almost verify: failed",
    ]
    assert "label" not in table(out)[1]


def test_show_prints_what_code_kept_and_nothing_the_implementer_said(
    tmp_path, monkeypatch, capsys
):
    make_label_kit(tmp_path, monkeypatch, capsys)
    assert main(["score", "--show", "W-01/almost"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("<run>\nW-01/almost\n</run>\n\n<events>\n")
    assert "implement: implemented, rounds 1, calls 1, refused 0\n" in out
    assert "verify: failed\n</events>" in out
    assert "holdout: tests the implementer never saw: exit code 1" in out
    assert "<review>\nnot reached\n</review>" in out
    assert "+yes, almost\n" in out  # git's diff of the checked commit
    assert "Writing." not in out and "Done." not in out


def test_the_kits_labels_wait_until_every_run_has_yours(
    tmp_path, monkeypatch, capsys
):
    make_label_kit(tmp_path, monkeypatch, capsys)
    theirs = ["score", "--labels", "kit/labels/reference.toml"]
    assert main(theirs) == 1
    err = capsys.readouterr().err
    assert (
        "Error: label every run yourself before you read the kit's labels: "
        "labels/mine.toml has no answer for 2 of 2 runs (`factory score "
        "--show W-01/good+release`)"
    ) in err
    label(tmp_path, '"W-01/almost" = true\n')
    assert main(theirs) == 1
    assert "has no answer for 1 of 2 runs" in capsys.readouterr().err
    label(tmp_path, REFERENCE)
    assert main(theirs) == 0


def test_score_sets_the_judge_beside_your_labels(
    tmp_path, monkeypatch, capsys
):
    make_label_kit(tmp_path, monkeypatch, capsys)
    label(tmp_path, REFERENCE)
    assert main(["score", "--out", "reports/score.md"]) == 0
    out = capsys.readouterr().out
    lines = table(out)
    assert lines[0] == "# Judge agreement: run-quality, version 1"
    said = " ".join(lines)
    assert (
        "Runs: 2; attempts: 2 replays of kit scripts, 0 manual, 0 live."
        in (said)
    )
    assert (
        "Verdicts: labels/judge-v1.json of the kit, written for the course to "
        "stand in for a judge model; no model was called."
    ) in said
    assert lines[lines.index("| judge \\ labels | yes | no |") + 2 :][:2] == [
        "| yes | 0 | 1 |",
        "| no | 1 | 0 |",
    ]
    assert "| agreement | 0/2 (95% CI 0%–66%) |" in said
    assert "- W-01/good+release: labels no, judge yes" in lines
    assert "- end (pass): It merged." in lines
    saved = (tmp_path / "reports/score.md").read_text()
    assert saved + "saved: reports/score.md\n" == out


def test_the_version_line_chooses_the_verdicts_never_the_words(
    tmp_path, monkeypatch, capsys
):
    make_label_kit(tmp_path, monkeypatch, capsys)
    label(tmp_path, REFERENCE)
    rubric = tmp_path / "rubrics/run-quality.toml"
    rubric.write_text(RUBRIC.replace("say it is done", "do what it should"))
    main(["score"])
    assert "| agreement | 0/2 " in " ".join(table(capsys.readouterr().out))
    rubric.write_text(RUBRIC.replace("version = 1", "version = 2"))
    main(["score"])
    out = " ".join(table(capsys.readouterr().out))
    assert "| agreement | 2/2 (95% CI 34%–100%) |" in out
    rubric.write_text(RUBRIC.replace("version = 1", "version = 3"))
    assert main(["score"]) == 1
    assert (
        "Error: the kit has no written verdicts for run-quality version 3"
    ) in capsys.readouterr().err


def test_a_run_the_judge_gave_no_verdict_for_agrees_with_nothing(
    tmp_path, monkeypatch, capsys
):
    one = {1: {"W-01/almost": VERDICTS[2]["W-01/almost"]}}
    make_label_kit(tmp_path, monkeypatch, capsys, one)
    label(tmp_path, REFERENCE)
    assert main(["score"]) == 0
    out = capsys.readouterr().out
    assert "No verdict for 1 run: none agrees.\n" in out  # Day 28: "1 run"
    assert "| agreement | 1/2 (95% CI 9%–91%) |" in " ".join(table(out))
    assert "- W-01/good+release: labels no, judge no verdict\n" in out


LEFT = "has no answer for 1 of 2 runs, the first W-01/good+release"
OTHER = "W-09 is not a run of history/bench-label.jsonl"
WORD = "labels/mine.toml: W-01/almost: an answer is true or false"


@pytest.mark.parametrize(
    ("text", "error"),
    [
        ('"W-01/almost" = true\n', LEFT),
        (REFERENCE + '"W-09" = true\n', OTHER),
        ('"W-01/almost" = "yes"\n', WORD),
    ],
)
def test_your_labels_answer_every_run_and_no_other_true_or_false(
    tmp_path, monkeypatch, capsys, text, error
):
    make_label_kit(tmp_path, monkeypatch, capsys)
    label(tmp_path, text)
    assert main(["score"]) == 1
    assert error in capsys.readouterr().err


def test_score_needs_a_bench_and_a_rubric(tmp_path, monkeypatch, capsys):
    make_label_kit(tmp_path, monkeypatch, capsys)
    label(tmp_path, REFERENCE)
    (tmp_path / "rubrics/run-quality.toml").unlink()
    assert main(["score"]) == 1
    err = capsys.readouterr().err
    assert "Error: no rubrics/run-quality.toml: copy the kit's (" in err
    (tmp_path / "history/bench-label.jsonl").unlink()
    assert main(["score"]) == 1
    assert (
        "Error: no runs in history/bench-label.jsonl: run `factory bench "
        "--list label`"
    ) in capsys.readouterr().err
