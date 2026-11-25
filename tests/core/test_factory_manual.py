"""Day 30: the factory pointed at a product, on the manual and live routes.

`route = "manual"`: every stage that would ask a model writes the
question to state/asks/ and ends with exit code 3; the person's answer in
state/answers/ goes through the same checks as a model's. The live route
starts a program in the worktree: here a small one written for the test,
which plays the three endings of the kit's standin/agent.py.
"""

import sys

from test_factory_cli import (
    ANSWER,
    CHEAP,
    POLICY_TEXT,
    RUBRIC_TEXT,
    STAGES,
    TRIAGE,
    make_factory,
    practice,
)

from changeworks.core.factory.cli import main
from changeworks.core.factory.history import read
from changeworks.core.factory.store import load_item
from changeworks.core.harness.repo import snapshot

MANUAL = STAGES + 'route = "manual"\ninbox = "requests"\n' + TRIAGE
GOOD = '{"findings": [{"criterion": "tests", "passed": true, "why": "A."}, ' \
       '{"criterion": "scope", "passed": true, "why": "B."}]}'  # fmt: skip
AGENT = """\
import pathlib, sys
brief = sys.stdin.read()
mode = sys.argv[1]
if mode == "change":
    pathlib.Path("done.txt").write_text("yes")
print(f"mode {mode}, {len(brief.splitlines())} lines")
sys.exit(1 if mode == "fail" else 0)
"""


def answer(tmp_path, name: str, text: str) -> None:
    (tmp_path / "state/answers").mkdir(parents=True, exist_ok=True)
    (tmp_path / "state/answers" / name).write_text(text)


def make_product(tmp_path, monkeypatch, capsys) -> None:
    """Your own request in requests/, a policy on main, a rubric in the kit."""
    make_factory(tmp_path, monkeypatch, MANUAL)
    (tmp_path / "requests").mkdir()
    (tmp_path / "requests/REQ-01.md").write_text("The command line is off.\n")
    (tmp_path / "kit/rubrics").mkdir()
    (tmp_path / "kit/rubrics/change-quality.toml").write_text(RUBRIC_TEXT)
    repo = tmp_path / "practice"
    (repo / ".factory").mkdir()
    (repo / ".factory/policy.toml").write_text(POLICY_TEXT)
    snapshot(repo, "Add the factory's policy")
    assert main(["intake"]) == 0
    capsys.readouterr()


def make_approved(tmp_path, monkeypatch, capsys) -> None:
    make_product(tmp_path, monkeypatch, capsys)
    answer(tmp_path, "W-01-triage.json", ANSWER)
    answer(tmp_path, "W-01-spec.toml", CHEAP)
    main(["triage"])
    main(["spec"])
    main(["approve", "W-01", "--by", "Ana"])
    capsys.readouterr()


def test_intake_reads_your_inbox_and_triage_asks_a_person(
    tmp_path, monkeypatch, capsys
):
    make_product(tmp_path, monkeypatch, capsys)
    assert main(["triage"]) == 3
    out = capsys.readouterr().out
    assert out == (
        "W-01  asked: state/asks/W-01-triage.txt; answer in\n"
        "      state/answers/W-01-triage.json\n"
        "waiting for a person: 1; then run\n"
        "`factory triage` again\n"
    )
    asked = (tmp_path / "state/asks/W-01-triage.txt").read_text()
    assert asked.startswith("You sort one request for a small command-line")
    assert "The command line is off." in asked
    assert load_item("W-01").status == "new"
    answer(tmp_path, "W-01-triage.json", ANSWER)  # it says low
    assert main(["triage"]) == 0
    out = capsys.readouterr().out
    assert "W-01  ready       bug       medium  Fix the total\n" in out
    assert "risk: the model said low, the floor says medium" in out
    assert "(your answers stand in for a model: code checks them" in out


def test_a_malformed_triage_answer_is_refused_and_triaged_again(
    tmp_path, monkeypatch, capsys
):
    make_product(tmp_path, monkeypatch, capsys)
    answer(tmp_path, "W-01-triage.json", ANSWER.replace('"bug"', '"bugfix"'))
    assert main(["triage"]) == 0
    out = capsys.readouterr().out
    assert "W-01  needs_info  -         high    -\n" in out
    assert "answer refused: type: Input should be 'bug', 'feature'" in out
    assert main(["triage", "W-01"]) == 1
    assert "W-01 is needs_info: --again triages" in capsys.readouterr().err
    answer(tmp_path, "W-01-triage.json", ANSWER)
    assert main(["triage", "W-01", "--again"]) == 0
    assert load_item("W-01").status == "ready"


def test_a_spec_is_asked_for_and_a_draft_that_is_no_spec_is_refused(
    tmp_path, monkeypatch, capsys
):
    make_product(tmp_path, monkeypatch, capsys)
    answer(tmp_path, "W-01-triage.json", ANSWER)
    main(["triage"])
    capsys.readouterr()
    assert main(["spec"]) == 3
    assert "W-01  asked: state/asks/W-01-spec.txt;" in capsys.readouterr().out
    answer(tmp_path, "W-01-spec.toml", CHEAP.replace("[[evidence]]", "[[x]]"))
    assert main(["spec"]) == 0
    out = capsys.readouterr().out
    assert "W-01  needs_info\n      the draft is not a spec: x: Extra" in out
    answer(tmp_path, "W-01-spec.toml", CHEAP)
    assert main(["spec", "W-01", "--again"]) == 0
    assert load_item("W-01").status == "specced"


def test_implement_waits_for_your_change_then_checks_and_commits_it(
    tmp_path, monkeypatch, capsys
):
    make_approved(tmp_path, monkeypatch, capsys)
    assert main(["implement", "W-01"]) == 3
    out = capsys.readouterr().out
    assert "implementer: a person, in the worktree (manual)\n" in out
    assert "asked: state/asks/W-01-implement.txt; change the files in " in out
    assert "`factory implement W-01` again\n" in out
    task = (tmp_path / "state/asks/W-01-implement.txt").read_text()
    assert task.startswith("# Fix the total")
    (tmp_path / "state/worktrees/W-01/done.txt").write_text("yes")
    assert main(["implement", "W-01"]) == 0
    out = capsys.readouterr().out
    assert (
        "W-01: worktree state/worktrees/W-01, branch factory/W-01, kept\n"
        in out
    )
    assert "W-01: implemented in 1 round; one commit on its branch" in out
    said = practice(tmp_path, "log", "-1", "--format=%b", "factory/W-01")
    assert "Work-Item: W-01" in said
    implement = [e for e in read(tmp_path / "history/runs.jsonl")
                 if e.stage == "implement"]  # fmt: skip
    assert [(e.route, e.outcome) for e in implement] == [
        ("manual", "implemented")
    ]


def test_a_change_that_fails_its_evidence_stays_for_the_person_to_fix(
    tmp_path, monkeypatch, capsys
):
    make_approved(tmp_path, monkeypatch, capsys)
    main(["implement", "W-01"])
    (tmp_path / "state/worktrees/W-01/other.txt").write_text("no")
    assert main(["implement", "W-01"]) == 1
    assert "W-01: failed after 1 round (max_rounds = 1);" in (
        capsys.readouterr().out
    )
    (tmp_path / "state/worktrees/W-01/done.txt").write_text("yes")
    assert main(["implement", "W-01", "--again"]) == 0
    assert (tmp_path / "state/worktrees/W-01/other.txt").is_file()


def test_verify_takes_a_persons_holdout_and_says_where_it_goes(
    tmp_path, monkeypatch, capsys
):
    make_approved(tmp_path, monkeypatch, capsys)
    main(["implement", "W-01"])
    (tmp_path / "state/worktrees/W-01/done.txt").write_text("yes")
    main(["implement", "W-01"])
    capsys.readouterr()
    assert main(["verify", "W-01"]) == 1
    out, err = capsys.readouterr()
    assert err == ""
    assert "no holdout tests exist for this item" in out
    assert "(manual route: tests written from the spec go in" in out
    answer(tmp_path, "W-01-holdout.py", "grep -qx yes done.txt\n")
    assert (
        main(
            [
                "verify",
                "W-01",
            ]
        )
        == 0
    )
    assert "  ok    holdout: tests the implementer never saw" in (
        capsys.readouterr().out
    )


def test_review_asks_a_person_and_refuses_a_malformed_answer(
    tmp_path, monkeypatch, capsys
):
    make_approved(tmp_path, monkeypatch, capsys)
    main(["implement", "W-01"])
    (tmp_path / "state/worktrees/W-01/done.txt").write_text("yes")
    main(["implement", "W-01"])
    answer(tmp_path, "W-01-holdout.py", "grep -qx yes done.txt\n")
    main(["verify", "W-01"])
    capsys.readouterr()
    assert main(["review", "W-01"]) == 3
    asked = (tmp_path / "state/asks/W-01-review.txt").read_text()
    assert "Rubric change-quality:\n- tests: " in asked
    assert "diff --git a/done.txt b/done.txt" in asked
    answer(tmp_path, "W-01-review.json", GOOD.replace("true", '"maybe"', 1))
    assert main(["review", "W-01"]) == 1
    err = capsys.readouterr().err
    assert (
        "W-01-review.json: findings.0.passed: Input should be a valid" in err
    )
    assert load_item("W-01").status == "verified"
    answer(tmp_path, "W-01-review.json", GOOD)
    assert main(["review", "W-01"]) == 0
    out = capsys.readouterr().out
    assert (
        "reviewer: a person, in state/answers/W-01-review.json (manual" in out
    )
    assert "W-01: reviewed: no objection\n" in out


def live(tmp_path, mode: str) -> None:
    """allow_live and a live_command: the test's own program, by mode."""
    (tmp_path / "agent.py").write_text(AGENT)
    command = f"{sys.executable} {tmp_path / 'agent.py'} {mode}"
    with (tmp_path / "factory.toml").open("a") as file:
        file.write(
            f'\n[implement]\nallow_live = true\nlive_command = "{command}"\n'
        )


def test_live_a_program_that_makes_the_change_gets_it_committed(
    tmp_path, monkeypatch, capsys
):
    make_approved(tmp_path, monkeypatch, capsys)
    live(tmp_path, "change")
    assert main(["implement", "W-01", "--live"]) == 0
    out = capsys.readouterr().out
    assert "implementer: live, the command `" in out
    assert (
        "round 1: the runner said completed_unverified; the evidence ag" in out
    )
    events = read(tmp_path / "history/runs.jsonl")
    assert events[-1].route == "live"
    assert main(["gate", "block3"]) == 1
    assert "a gate never starts a live program" in capsys.readouterr().err
    assert main(["bench"]) == 1
    assert "a bench never starts a live program" in capsys.readouterr().err


def test_live_a_program_that_fails_or_does_nothing_commits_nothing(
    tmp_path, monkeypatch, capsys
):
    make_approved(tmp_path, monkeypatch, capsys)
    live(tmp_path, "fail")
    assert main(["implement", "W-01", "--live"]) == 1
    out = capsys.readouterr().out
    assert "round 1: the runner said failed; the evidence says:" in out
    text = (tmp_path / "factory.toml").read_text().replace(" fail", " nothing")
    (tmp_path / "factory.toml").write_text(text)
    assert main(["implement", "W-01", "--live", "--again"]) == 1
    out = capsys.readouterr().out
    assert (
        "round 1: the runner said completed_unverified; the evidence says"
        in out
    )
    assert practice(tmp_path, "log", "--format=%s", "factory/W-01") == (
        practice(tmp_path, "log", "--format=%s", "main")
    )


def test_autonomy_says_earn_is_zero_when_the_table_sets_it(
    tmp_path, monkeypatch, capsys
):
    make_factory(tmp_path, monkeypatch, STAGES + "\n[autonomy]\nearn = 0\n")
    assert main(["autonomy"]) == 0
    assert capsys.readouterr().out.startswith(
        "autonomy: earn = 0 in [autonomy] of factory.toml: the stage table "
        "decides alone\n"
    )
