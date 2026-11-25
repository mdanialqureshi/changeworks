"""Day 21: the factory's block gate, on a kit small enough to read.

The kit of these tests is the one test_factory_cli.py builds, plus what
the gate needs: a seed and practice files to make a repository from, and
an expected.json with a `factory` list. No test needs uv or a model.
"""

import json
import shutil

import pytest
from test_factory_cli import POLICY_TEXT, make_verifiable

from changeworks.core.factory import cli
from changeworks.core.factory.cli import main
from changeworks.core.factory.gate import BY, HOME, play, with_paths
from changeworks.core.factory.store import load_item
from changeworks.core.harness.repo import git

SPEC, BOTH = ["spec"], ["spec", "release"]


def scenario(name, variant, people, asked, last, status, main_is) -> dict:
    """One row of the kit's `factory` list. W-01 is high risk here."""
    item = name.split("/")[0]
    want = {"risk": "high", "asked": asked, "last": last}
    want |= {"status": status, "main": main_is}
    return {"name": name, "item": item, "variant": variant} | {
        "people": people,
        "block3": want,
    }


YES = {"spec": "approve"}
ROWS = [
    scenario(
        "W-01/good", "good", YES, BOTH, "ship", "awaiting_human", "as it was"
    ),
    scenario(
        "W-01/good+release",
        "good",
        YES | {"release": "approve"},
        BOTH,
        "ship",
        "merged",
        "moved",
    ),
    scenario(
        "W-01/good+reject",
        "good",
        YES | {"release": "reject"},
        BOTH,
        "ship",
        "failed",
        "as it was",
    ),
    scenario(
        "W-01/almost", "almost", YES, SPEC, "verify", "failed", "as it was"
    ),
    scenario(
        "W-01/unapproved", "good", {}, SPEC, "spec", "specced", "as it was"
    ),
    scenario("W-03", "good", YES, [], "triage", "needs_info", "as it was"),
]


def make_gate_kit(tmp_path, monkeypatch, capsys, rows=ROWS):
    """make_verifiable, plus a seed, practice files and the scenarios."""
    make_verifiable(tmp_path, monkeypatch, capsys)
    kit = tmp_path / "kit"
    (kit / "seed").mkdir()
    (kit / "seed/a.py").write_text("print('a')\n")
    (kit / "practice/.factory").mkdir(parents=True)
    (kit / "practice/.factory/policy.toml").write_text(POLICY_TEXT)
    table = {"factory": rows}
    (kit / "expected.json").write_text(json.dumps(table), encoding="utf-8")
    return git(tmp_path / "practice", "rev-parse", "main")


def test_the_gate_plays_every_scenario_in_a_folder_of_its_own(
    tmp_path, monkeypatch, capsys
):
    before = make_gate_kit(tmp_path, monkeypatch, capsys)
    assert main(["gate", "block3"]) == 0
    out = capsys.readouterr().out
    lines = [" ".join(line.split()) for line in out.splitlines()]
    assert lines[0] == "block3 gate: 6 scenarios from expected.json"
    assert lines[1] == "scenario risk asked last status main"
    assert lines[2] == (
        "W-01/good high spec, release ship awaiting_human as it was PASS"
    )
    assert lines[3].endswith("ship merged moved PASS")
    assert lines[7] == "W-03 high - triage needs_info as it was PASS"
    assert "scenarios passing: 6/6 (95% CI 61%–100%)\n" in out
    assert out.endswith("block3 gate: PASS\n")
    one = tmp_path / HOME / "W-01-good+release"
    assert "release: merge: high risk: released by" in (
        (one / "output.txt").read_text()
    )
    assert (one / "practice/done.txt").read_text() == "yes"
    # your own repository and your own state are where they were
    assert git(tmp_path / "practice", "rev-parse", "main") == before
    assert not (tmp_path / "practice/done.txt").exists()
    assert load_item("W-01").status == "approved"


def test_a_scenario_that_ends_differently_is_named_and_fails_the_gate(
    tmp_path, monkeypatch, capsys
):
    rows = json.loads(json.dumps(ROWS[:2]))
    rows[0]["block3"] |= {"status": "merged", "main": "moved"}
    make_gate_kit(tmp_path, monkeypatch, capsys, rows)
    assert main(["gate", "block3"]) == 1
    out = capsys.readouterr().out
    assert "as it was  FAIL\n" in out
    assert "    status: expected merged, got awaiting_human\n" in out
    assert "    main: expected moved, got as it was\n" in out
    assert "scenarios passing: 1/2 (95% CI 9%–91%)\n" in out
    assert out.endswith("block3 gate: FAIL\n")


def test_the_gate_uses_your_stage_table(tmp_path, monkeypatch, capsys):
    row = json.loads(json.dumps(ROWS[0]))
    row["block3"]["risk"] = "medium"
    make_gate_kit(tmp_path, monkeypatch, capsys, [row])
    request = tmp_path / "kit/inbox/REQ-01.md"
    request.write_text("The total is wrong on the command line.\n")
    assert main(["gate", "block3"]) == 0  # medium risk: a person is asked
    path = tmp_path / "factory.toml"
    text = path.read_text().replace('["medium", "high"]', '["high"]')
    path.write_text(text)  # a valid table in which nobody is
    assert main(["gate", "block3"]) == 1
    out = capsys.readouterr().out
    assert "    asked: expected ['spec', 'release'], got ['spec']\n" in out
    assert "    status: expected awaiting_human, got merged\n" in out


def test_the_gate_plays_nothing_under_a_table_that_is_not_valid(
    tmp_path, monkeypatch, capsys
):
    make_gate_kit(tmp_path, monkeypatch, capsys, ROWS[:1])
    path = tmp_path / "factory.toml"
    text = path.read_text().replace('["medium", "high"]', '["medium"]')
    path.write_text(text)  # nobody decides a high-risk release
    assert main(["validate"]) == 1
    assert "factory.toml: NOT valid\n" in capsys.readouterr().out
    assert main(["gate", "block3"]) == 1
    said = capsys.readouterr()
    assert said.out == ""  # not one scenario line
    assert said.err == (
        "Error: factory.toml is not valid: a person decides every "
        "high-risk release (`factory validate` shows the table)\n"
    )
    assert not (tmp_path / HOME).exists()


def test_the_gate_refuses_to_start_while_a_live_runner_is_allowed(
    tmp_path, monkeypatch, capsys
):
    make_gate_kit(tmp_path, monkeypatch, capsys)
    live = '\n[implement]\nallow_live = true\nlive_command = "my-agent"\n'
    path = tmp_path / "factory.toml"
    path.write_text(path.read_text() + live)

    def never(*args, **kwargs):
        raise AssertionError("a live runner was made")

    monkeypatch.setattr(cli, "CommandRunner", never)
    assert main(["gate", "block3"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Error: a gate never starts a live program" in captured.err
    assert "allow_live = false" in captured.err
    assert not (tmp_path / HOME).exists()


def test_the_gate_types_no_live_flag_whatever_the_scenario_says(
    tmp_path, monkeypatch, capsys
):
    make_gate_kit(tmp_path, monkeypatch, capsys)
    shutil.rmtree(tmp_path / "state")  # play it here, from the start
    typed = []

    def record(argv: list[str]) -> int:
        typed.append(argv)
        return cli.main(argv)

    row = ROWS[1] | {"live": True, "variant": "good"}
    play(row, record)
    assert typed[0] == ["intake"]
    assert ["approve", "W-01", "--by", BY] in typed
    assert ["release", "W-01", "--by", BY] in typed
    assert not any("--live" in argv for argv in typed)


def test_a_kit_without_factory_scenarios_is_an_error_not_a_pass(
    tmp_path, monkeypatch, capsys
):
    make_gate_kit(tmp_path, monkeypatch, capsys, rows=[])
    assert main(["gate", "block3"]) == 1
    err = capsys.readouterr().err
    assert "Error: the kit's expected.json has no block3 scenarios" in err
    with pytest.raises(SystemExit):
        main(["gate", "block5"])  # argparse: not a gate (block4: Day 28)


def test_with_paths_changes_two_lines_and_keeps_your_table():
    text = (
        '# mine\nkit = "../factory-kit-v1"\nrepo = "/home/me/real-work"\n'
        'stages = [\n    { name = "ship", by = "code" },\n]\n\n'
        "[implement]\nmax_rounds = 2\n"
    )
    new = with_paths(text, "/k it", "/gate/practice")
    assert new.startswith('kit = "/k it"\nrepo = "/gate/practice"\n# mine\n')
    assert "real-work" not in new and "factory-kit-v1" not in new
    assert new.endswith(text.split("stages")[1])
    assert with_paths("[hooks]\nenabled = true\n", "/k").startswith(
        'kit = "/k"\n[hooks]'
    )
