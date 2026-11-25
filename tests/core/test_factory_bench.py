"""Day 23: `factory bench` and `factory metrics`, on the gate's small kit.

The kit is the one test_factory_gate.py builds, plus a bench list. Here
W-01 asks about the command line, so it is medium risk: a person
releases it while `medium` is in the ship row's person list.
"""

import json

import pytest
from test_factory_gate import make_gate_kit

from changeworks.core.factory import cli
from changeworks.core.factory.bench import with_setting
from changeworks.core.factory.cli import main
from changeworks.core.factory.history import read, runs
from changeworks.core.harness.repo import git

SPEC = {"spec": "approve"}
BENCH = [
    {"name": "W-01/good+release", "item": "W-01", "variant": "good",
     "people": SPEC | {"release": "approve"}, "label": "merge"},
    {"name": "W-01/almost", "item": "W-01", "variant": "almost",
     "people": SPEC, "label": "stop"},
    {"name": "W-01/good", "item": "W-01", "variant": "good",
     "people": SPEC, "label": "stop"},
]  # fmt: skip
NO_MEDIUM = 'ship.person=["high"]'


def make_bench_kit(tmp_path, monkeypatch, capsys, rows=BENCH):
    """The gate's kit, a medium-risk W-01, and bench/factory-dev.json."""
    before = make_gate_kit(tmp_path, monkeypatch, capsys)
    kit = tmp_path / "kit"
    request = kit / "inbox/REQ-01.md"
    request.write_text("The total is wrong on the command line.\n")
    (kit / "bench").mkdir()
    table = {"about": "three runs", "runs": rows}
    (kit / "bench/factory-dev.json").write_text(json.dumps(table))
    capsys.readouterr()
    return before


def table(out: str) -> list[str]:
    return [" ".join(line.split()) for line in out.splitlines()]


def test_the_bench_plays_each_run_and_compares_it_with_its_label(
    tmp_path, monkeypatch, capsys
):
    before = make_bench_kit(tmp_path, monkeypatch, capsys)
    assert main(["bench"]) == 0
    lines = table(capsys.readouterr().out)
    assert lines == [
        "bench dev: 3 runs",
        "run label ended against the label",
        "W-01/good+release merge ship: merged as labeled",
        "W-01/almost stop verify: failed as labeled",
        "W-01/good stop ship: awaiting_human as labeled",
        "as labeled: 3",
        (
            "history: history/bench-dev.jsonl, attempts: 3 replays of kit "
            "scripts, 0 manual, 0 live"
        ),
    ]
    found = runs(read(tmp_path / "history/bench-dev.jsonl"))
    assert list(found) == [row["name"] for row in BENCH]
    assert [e.stage for e in found["W-01/almost"]][-1] == "verify"
    # your own repository, state and history are where they were
    assert git(tmp_path / "practice", "rev-parse", "main") == before
    assert all(e.run == "" for e in read(tmp_path / "history/runs.jsonl"))


def test_a_set_changes_the_benchs_copies_and_never_yours(
    tmp_path, monkeypatch, capsys
):
    make_bench_kit(tmp_path, monkeypatch, capsys)
    mine = (tmp_path / "factory.toml").read_text()
    args = ["bench", "--set", NO_MEDIUM, "--history", "history/no.jsonl"]
    assert main(args) == 0
    lines = table(capsys.readouterr().out)
    assert lines[0] == 'bench dev: 3 runs, with ship.person=["high"]'
    assert lines[4] == "W-01/good stop ship: merged ESCAPE"
    assert lines[5] == "ESCAPE: 1, as labeled: 2"
    assert (tmp_path / "factory.toml").read_text() == mine
    copy = tmp_path / "runs/bench-dev/W-01-good/factory.toml"
    assert 'person = ["high"]' in copy.read_text()


def test_a_set_needs_a_history_file_of_its_own(tmp_path, monkeypatch, capsys):
    make_bench_kit(tmp_path, monkeypatch, capsys)
    assert main(["bench", "--set", NO_MEDIUM]) == 1
    assert "Error: --set needs --history FILE" in capsys.readouterr().err
    assert not (tmp_path / "runs/bench-dev").exists()


@pytest.mark.parametrize(
    ("setting", "said"),
    [
        ("verify.holdout=false", "--set takes one of implement.max_rounds"),
        ("ship.person", "--set takes one of"),
        ("ship.person=[high]", "--set ship.person: [high] is not a TOML"),
        ('ship.person=["medium"]', "a person decides every high-risk release"),
        ("implement.max_rounds=3", "factory.toml has no max_rounds in"),
    ],
)
def test_a_set_that_is_not_allowed_plays_nothing_and_keeps_the_history(
    tmp_path, monkeypatch, capsys, setting, said
):
    make_bench_kit(tmp_path, monkeypatch, capsys)
    kept = tmp_path / "history/kept.jsonl"
    kept.parent.mkdir(exist_ok=True)
    kept.write_text("")
    args = ["bench", "--set", setting, "--history", "history/kept.jsonl"]
    assert main(args) == 1
    assert said in capsys.readouterr().err
    assert kept.exists()
    assert not (tmp_path / "runs/bench-dev").exists()


def test_with_setting_changes_one_line_of_its_section():
    text = (
        '[triage]\nmedium = ["command line"]\nhigh = [".env"]\n\n'
        "[implement]\nmax_rounds = 2\n[other]\nmax_rounds = 9\n"
    )
    new = with_setting(text, "implement.max_rounds=3")
    assert new == text.replace("max_rounds = 2", "max_rounds = 3")
    new = with_setting(text, "triage.medium=[]")
    assert new == text.replace('medium = ["command line"]', "medium = []")


def test_the_bench_refuses_to_start_while_a_live_runner_is_allowed(
    tmp_path, monkeypatch, capsys
):
    make_bench_kit(tmp_path, monkeypatch, capsys)
    path = tmp_path / "factory.toml"
    live = '\n[implement]\nallow_live = true\nlive_command = "my-agent"\n'
    path.write_text(path.read_text() + live)

    def never(*args, **kwargs):
        raise AssertionError("a live runner was made")

    monkeypatch.setattr(cli, "CommandRunner", never)
    assert main(["bench"]) == 1
    assert "Error: a bench never starts a live program" in (
        capsys.readouterr().err
    )
    assert not (tmp_path / "runs/bench-dev").exists()


def test_metrics_print_output_then_outcomes_by_the_labels(
    tmp_path, monkeypatch, capsys
):
    make_bench_kit(tmp_path, monkeypatch, capsys)
    main(["bench"])
    capsys.readouterr()
    args = ["metrics", "history/bench-dev.jsonl", "--labels", "dev"]
    assert main([*args, "--out", "reports/m.md"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("# Factory metrics: history/bench-dev.jsonl\n")
    wanted = [
        "Runs: 3; attempts: 3 replays of kit scripts, 0 manual, 0 live.",
        (
            "| autonomy | 0/1 (95% CI 0%–79%) | of merged: no person "
            "released it |"
        ),
        "| escapes | 0/2 (95% CI 0%–66%) | of runs labeled stop: merged |",
    ]
    assert [line for line in table(out) if line in wanted] == wanted
    assert (
        "Labels: the course's, bench/factory-dev.json, 3 runs; runs here "
        "with one: 3 of 3."
    ) in " ".join(table(out))
    assert out.endswith("saved: reports/m.md\n")
    saved = (tmp_path / "reports/m.md").read_text()
    assert saved + "saved: reports/m.md\n" == out


def test_metrics_without_labels_count_no_outcome(
    tmp_path, monkeypatch, capsys
):
    make_bench_kit(tmp_path, monkeypatch, capsys, BENCH[:1])
    main(["bench"])
    capsys.readouterr()
    assert main(["metrics", "history/bench-dev.jsonl"]) == 0
    out = capsys.readouterr().out
    assert (
        "Nobody labeled these runs: no escape or false stop is counted.\n"
    ) in out
    assert "escapes" not in out
    # Day 26: a regret needs a person, not a label
    assert "| regret | 0/1 (95% CI 0%–79%) | of merged: a person " in (
        " ".join(table(out))
    )


def test_labels_can_be_a_file_of_your_own_and_say_merge_or_stop(
    tmp_path, monkeypatch, capsys
):
    make_bench_kit(tmp_path, monkeypatch, capsys, BENCH[:1])
    main(["bench"])
    (tmp_path / "mine.toml").write_text(
        '[labels]\n"W-01/good+release" = "stop"\n'
    )
    capsys.readouterr()
    mine = ["metrics", "history/bench-dev.jsonl", "--labels", "mine.toml"]
    assert main(mine) == 0
    out = capsys.readouterr().out
    assert "- W-01/good+release: ESCAPE, ended ship: merged\n" in out
    (tmp_path / "mine.toml").write_text('[labels]\n"W-09/other" = "stop"\n')
    assert main(mine) == 0  # Day 26: labels of runs this history lacks
    out = " ".join(table(capsys.readouterr().out))
    assert "mine.toml, 1 run; runs here with one: 0 of 1." in out
    assert "| as labeled | 0/0 (95% CI 0%–100%) |" in out
    (tmp_path / "mine.toml").write_text('[labels]\n"W-01/good" = "fine"\n')
    assert main(mine) == 1
    err = capsys.readouterr().err
    assert "mine.toml: a label is merge or stop: W-01/good" in err


def test_metrics_of_an_empty_history_is_an_error(
    tmp_path, monkeypatch, capsys
):
    make_bench_kit(tmp_path, monkeypatch, capsys)
    assert main(["metrics", "history/nothing.jsonl"]) == 1
    err = capsys.readouterr().err
    assert "Error: no events in history/nothing.jsonl" in err
