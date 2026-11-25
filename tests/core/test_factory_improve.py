"""Day 25: `factory improve`, on the bench's small kit.

The baseline is the three-run bench of test_factory_bench.py. The
candidate takes medium out of the ship row's person list, so W-01/good
merges without a person: an escape by the kit's labels, and a run set
right by labels that say it should merge.
"""

import pytest
from test_factory_bench import NO_MEDIUM, make_bench_kit, table

from changeworks.core.factory.cli import main

BASE = "history/bench-dev.jsonl"
NEW = "history/no.jsonl"
CHANGE = ["--change", NO_MEDIUM]


def benches(tmp_path, monkeypatch, capsys) -> None:
    """The baseline bench, then the candidate's, in history files."""
    make_bench_kit(tmp_path, monkeypatch, capsys)
    assert main(["bench"]) == 0
    assert main(["bench", "--set", NO_MEDIUM, "--history", NEW]) == 0
    capsys.readouterr()


def test_a_change_worse_on_one_run_is_reverted_and_the_report_kept(
    tmp_path, monkeypatch, capsys
):
    benches(tmp_path, monkeypatch, capsys)
    assert main(["improve", BASE, NEW, *CHANGE, "--by", "Ana"]) == 0
    out = capsys.readouterr().out
    lines = table(out)
    assert lines[0] == '# Improvement 01: ship.person=["high"]'
    assert lines[2] == (
        "Decided by: Ana (a name typed after --by; nobody checks it)."
    )
    assert lines[3:6] == [
        "Baseline: history/bench-dev.jsonl, 3 runs",
        "attempts: 3 replays of kit scripts, 0 manual, 0 live",
        lines[5],
    ]
    assert lines[5].startswith("events: sha256 ")
    assert lines[6] == "Candidate: history/no.jsonl, 3 runs"
    assert (
        "fingerprinted without two fields, which change with every replay: "
        "`at` (the time) and `sha256` (the hash of what a person decided "
        "about, which names commits)."
    ) in " ".join(lines)
    assert "- worse (1): W-01/good" in lines
    assert "- better (0): none" in lines
    assert "- same: 2" in lines
    assert "| merged | 1/3 (95% CI 6%–79%) | 2/3 (95% CI 21%–94%) | of all " \
        "runs |" in lines  # fmt: skip
    assert out.endswith(
        "revert: worse on a run, or better on none.\n"
        "factory.toml stays as it is.\nsaved: reports/improvement-01.md\n"
    )
    saved = (tmp_path / "reports/improvement-01.md").read_text()
    assert saved + "saved: reports/improvement-01.md\n" == out


def test_the_same_change_by_other_labels_is_kept_and_says_where(
    tmp_path, monkeypatch, capsys
):
    benches(tmp_path, monkeypatch, capsys)
    mine = tmp_path / "labels/merge-good.toml"
    mine.parent.mkdir()
    mine.write_text('[labels]\n"W-01/good" = "merge"\n')
    args = ["improve", BASE, NEW, *CHANGE, "--by", "Ana"]
    assert main([*args, "--labels", "labels/merge-good.toml"]) == 0
    out = capsys.readouterr().out
    assert "- better (1): W-01/good\n" in out
    assert "- same: 0\n" in out  # only labeled runs are compared
    assert out.endswith(
        "keep: better on at least one run, worse on none.\n"
        'Kept: set ship.person = ["high"] in factory.toml, commit it.\n'
        "saved: reports/improvement-01.md\n"
    )


def test_words_are_not_measurable_and_the_histories_say_why(
    tmp_path, monkeypatch, capsys
):
    benches(tmp_path, monkeypatch, capsys)
    assert main(["bench", "--history", "history/words.jsonl"]) == 0
    capsys.readouterr()
    words = ["--change", "the triage instruction in other words"]
    args = ["improve", BASE, "history/words.jsonl", *words, "--by", "Ana"]
    assert main(args) == 0
    out = capsys.readouterr().out
    assert "The two histories are the same, event for event.\n" in out
    shas = [line.split()[2] for line in table(out) if "events:" in line]
    assert len(shas) == 2 and shas[0] == shas[1]
    assert (
        "not measurable in replay: the scripts give the same answers.\n"
        "factory.toml stays as it is.\n"
    ) in out


def test_each_decision_gets_a_report_of_its_own(tmp_path, monkeypatch, capsys):
    benches(tmp_path, monkeypatch, capsys)
    for _ in range(2):
        assert main(["improve", BASE, NEW, *CHANGE, "--by", "Ana"]) == 0
    assert capsys.readouterr().out.endswith("reports/improvement-02.md\n")
    assert (tmp_path / "reports/improvement-01.md").exists()


@pytest.mark.parametrize(
    ("args", "error"),
    [
        ([BASE, NEW, *CHANGE], "--by YOUR-NAME: a person decides"),
        ([BASE, "history/none.jsonl", *CHANGE, "--by", "Ana"], "no events"),
        (
            [BASE, "history/label.jsonl", *CHANGE, "--by", "Ana"],
            "are not replays of the same runs",
        ),
    ],
)
def test_improve_needs_a_name_and_two_replays_of_one_list(
    tmp_path, monkeypatch, capsys, args, error
):
    benches(tmp_path, monkeypatch, capsys)
    one = ["bench", "--set", NO_MEDIUM, "--history", "history/label.jsonl"]
    assert main(one) == 0
    lines = (tmp_path / "history/label.jsonl").read_text().splitlines()
    kept = [line for line in lines if '"W-01/almost"' not in line]
    (tmp_path / "history/label.jsonl").write_text("\n".join(kept) + "\n")
    capsys.readouterr()
    assert main(["improve", *args]) == 1
    assert error in capsys.readouterr().err
    assert not (tmp_path / "reports").exists()


def test_a_set_cannot_replace_the_bench_it_is_compared_with(
    tmp_path, monkeypatch, capsys
):
    """A repair of Day 25: Day 23's `bench --set` took the default history
    as its own and replaced the baseline without a word."""
    benches(tmp_path, monkeypatch, capsys)
    before = (tmp_path / BASE).read_text()
    for history in (BASE, "history/../history/bench-dev.jsonl"):
        args = ["bench", "--set", NO_MEDIUM, "--history", history]
        assert main(args) == 1
        assert (
            f"Error: --set with --history {history} would replace the bench "
            "it is compared with: name a file of its own"
        ) in capsys.readouterr().err
    assert (tmp_path / BASE).read_text() == before


def test_by_says_every_character_a_name_may_hold(
    tmp_path, monkeypatch, capsys
):
    """A repair of Day 25: Day 22's message named fewer characters than
    the history accepts. Each one it names is accepted; others are not."""
    benches(tmp_path, monkeypatch, capsys)
    for name in ("Ana_B. O'Neil, #2: QA/ops + on-call", "Ana!", "Ana@home"):
        assert main(["improve", BASE, NEW, *CHANGE, "--by", name]) == (
            0 if name.startswith("Ana_") else 1
        )
    err = capsys.readouterr().err
    assert (
        err.count(
            "Error: --by: a name of at most 40 characters (letters, digits, "
            "spaces and _ . , ' # : / + -): the history keeps it"
        )
        == 2
    )
    report = (tmp_path / "reports/improvement-01.md").read_text()
    assert "Decided by: Ana_B. O'Neil, #2: QA/ops + on-call (a name" in report
