"""Day 28: `factory gate block4`, on the bench's small kit.

There W-01 is medium risk. A row types its commands in order in a folder
of its own and is compared on exit codes, statuses, events and level.
"""

import json

import pytest
from test_factory_bench import make_bench_kit
from test_factory_cli import STAGES

from changeworks.core.factory import cli
from changeworks.core.factory.cli import main
from changeworks.core.factory.gate4 import row_settings, with_earn
from changeworks.core.harness.repo import git

WALK = ["intake new", "triage ready", "spec specced", "approve approved",
        "implement implemented", "verify verified", "review reviewed"]  # fmt: skip
TO_MAIN = [["intake"], ["run", "W-01"], ["approve", "W-01", "--by", "Ana"],
           ["run", "W-01"]]  # fmt: skip
WAITS = {
    "name": "waits",
    "settings": {"ship.person": ["high"], "autonomy.earn": 2},
    "commands": TO_MAIN,
    "expect": {
        "exits": [0, 3, 0, 3],
        "status": {"W-01": "awaiting_human"},
        "events": {"W-01": [*WALK, "ship awaiting_human"]},
        "level": 1,
    },
}
ALONE = {
    "name": "alone",
    "settings": {"ship.person": ["high"], "autonomy.earn": 0},
    "commands": TO_MAIN,
    "expect": {
        "exits": [0, 3, 0, 0],
        "status": {"W-01": "merged"},
        "events": {"W-01": [*WALK, "ship merged"]},
        "level": 2,
    },
}


def make_block4_kit(tmp_path, monkeypatch, capsys, rows=(WAITS, ALONE)):
    before = make_bench_kit(tmp_path, monkeypatch, capsys)
    path = tmp_path / "kit/expected.json"
    table = json.loads(path.read_text())
    path.write_text(json.dumps(table | {"block4": list(rows)}))
    return before


def test_the_gate_types_each_row_in_a_folder_of_its_own(
    tmp_path, monkeypatch, capsys
):
    before = make_block4_kit(tmp_path, monkeypatch, capsys)
    history = (tmp_path / "history/runs.jsonl").read_text()
    assert main(["gate", "block4"]) == 0
    lines = [" ".join(x.split()) for x in capsys.readouterr().out.splitlines()]
    assert lines[:4] == [
        "block4 gate: 2 rows from expected.json",
        "row commands level items",
        "waits 4 1 W-01 awaiting_human PASS",
        "alone 4 2 W-01 merged PASS",
    ]
    assert lines[-2:] == [
        "rows passing: 2/2 (95% CI 34%–100%)",
        "block4 gate: PASS",
    ]
    out = (tmp_path / "runs/gate-block4/waits/output.txt").read_text()
    assert out.startswith("$ factory intake\n")
    assert "$ factory approve W-01 --by Ana\n" in out
    copy = (tmp_path / "runs/gate-block4/alone/factory.toml").read_text()
    assert "earn = 0" in copy
    # your own repository, state and history are where they were
    assert git(tmp_path / "practice", "rev-parse", "main") == before
    assert (tmp_path / "history/runs.jsonl").read_text() == history


def test_a_row_that_ends_differently_is_named_and_fails_the_gate(
    tmp_path, monkeypatch, capsys
):
    wrong = json.loads(json.dumps(WAITS))
    wrong["expect"]["level"] = 2
    wrong["expect"]["events"]["W-01"][-1] = "ship merged"
    make_block4_kit(tmp_path, monkeypatch, capsys, [wrong])
    assert main(["gate", "block4"]) == 1
    out = capsys.readouterr().out
    assert "waits         4      1  W-01 awaiting_human  FAIL\n" in out
    assert "    W-01 events, expected: intake new, " in out
    assert out.count("ship awaiting_human") == 1
    assert "    level: expected 2, got 1\n" in out
    assert out.endswith("block4 gate: FAIL\n")


def test_the_gate_refuses_to_start_while_a_live_runner_is_allowed(
    tmp_path, monkeypatch, capsys
):
    make_block4_kit(tmp_path, monkeypatch, capsys)
    path = tmp_path / "factory.toml"
    live = '\n[implement]\nallow_live = true\nlive_command = "my-agent"\n'
    path.write_text(path.read_text() + live)

    def never(*args, **kwargs):
        raise AssertionError("a live runner was made")

    monkeypatch.setattr(cli, "CommandRunner", never)
    assert main(["gate", "block4"]) == 1
    assert "Error: a gate never starts a live program" in (
        capsys.readouterr().err
    )
    assert not (tmp_path / "runs/gate-block4").exists()


def test_a_kit_without_block4_rows_is_an_error_not_a_pass(
    tmp_path, monkeypatch, capsys
):
    make_block4_kit(tmp_path, monkeypatch, capsys, [])
    assert main(["gate", "block4"]) == 1
    assert "Error: the kit's expected.json has no block4 rows" in (
        capsys.readouterr().err
    )


def test_with_earn_changes_the_line_or_adds_the_table():
    text = "[implement]\nearn = 9\n\n[autonomy]\n# why\nearn = 2\n"
    assert with_earn(text, 5) == text.replace("earn = 2", "earn = 5")
    assert with_earn("kit = 'k'\n", 3) == "kit = 'k'\n\n[autonomy]\nearn = 3\n"


def test_a_row_cannot_make_a_table_that_is_not_valid():
    with pytest.raises(ValueError, match="every high-risk release"):
        row_settings(STAGES, {"ship.person": ["medium"]})
    with pytest.raises(ValueError, match="--set takes one of"):
        row_settings(STAGES, {"verify.holdout": False})
