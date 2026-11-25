"""Day 31: `factory defense`, the checklist of what code can check.

Each test builds a small repository: a freeze record tagged factory-rc1,
then a final report that names that record's SHA-256, committed once.
"""

import hashlib
import json

from changeworks.core.factory.cli import main
from changeworks.core.factory.defense import HEADINGS, headings, named
from changeworks.core.harness.repo import git, snapshot

DEFENSE = "\n".join(
    f"## {name}\nSee `reports/factory-final.json`.\n" for name in HEADINGS
)


def make_defended(tmp_path, monkeypatch, defense: str = DEFENSE) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "reports").mkdir()
    freeze = '{"files": {}}\n'
    (tmp_path / "reports/factory-freeze.json").write_text(freeze)
    snapshot(tmp_path, "freeze")
    git(tmp_path, "tag", "factory-rc1")
    mark = hashlib.sha256(freeze.encode()).hexdigest()
    final = {"freeze": {"sha256": mark}, "outcomes": {"as labeled": "10/12"}}
    (tmp_path / "reports/factory-final.json").write_text(
        json.dumps(final, indent=2) + "\n"
    )
    snapshot(tmp_path, "final, once")
    (tmp_path / "notes").mkdir()
    (tmp_path / "notes/defense.md").write_text(defense)


def test_a_defense_with_the_eight_headings_and_the_report_holds(
    tmp_path, monkeypatch, capsys
):
    make_defended(tmp_path, monkeypatch)
    assert main(["defense"]) == 0
    assert capsys.readouterr().out == (
        "defense checklist\n"
        "  ok    notes/defense.md: the eight headings, in order\n"
        "  ok    notes/defense.md: 1 files named, all here\n"
        "  ok    reports/factory-final.json: as its one commit holds it\n"
        "  ok    reports/factory-final.json: measured the freeze factory-rc1 "
        "holds\n"
        "defense: 4 of 4 hold\n"
        "(files and fingerprints: whether it is true is for a person)\n"
    )


def test_one_character_of_the_final_report_changed_is_named(
    tmp_path, monkeypatch, capsys
):
    make_defended(tmp_path, monkeypatch)
    path = tmp_path / "reports/factory-final.json"
    path.write_text(path.read_text().replace("10/12", "11/12"))
    assert main(["defense"]) == 1
    out = capsys.readouterr().out
    assert (
        "  FAIL  reports/factory-final.json: as its one commit holds it\n"
        in (out)
    )
    assert " now, " in out and " as committed in " in out
    assert "defense: 3 of 4 hold\n" in out


def test_a_second_commit_of_the_final_report_is_named(
    tmp_path, monkeypatch, capsys
):
    make_defended(tmp_path, monkeypatch)
    path = tmp_path / "reports/factory-final.json"
    path.write_text(path.read_text().replace("10/12", "11/12"))
    snapshot(tmp_path, "a better number")
    assert main(["defense"]) == 1
    assert (
        "2 commits change reports/factory-final.json: the final runs once"
        in capsys.readouterr().out
    )


def test_a_final_that_measured_another_freeze_is_named(
    tmp_path, monkeypatch, capsys
):
    make_defended(tmp_path, monkeypatch)
    git(tmp_path, "tag", "-d", "factory-rc1")
    (tmp_path / "reports/factory-freeze.json").write_text('{"files": 1}\n')
    snapshot(tmp_path, "freeze again")
    git(tmp_path, "tag", "factory-rc1")
    assert main(["defense"]) == 1
    out = capsys.readouterr().out
    assert "FAIL  reports/factory-final.json: measured the freeze" in out
    assert "the final measured " in out and "; factory-rc1 holds " in out


def test_headings_out_of_order_or_renamed_are_named():
    assert headings(DEFENSE) == ""
    swapped = DEFENSE.replace("## Baseline", "## Base line")
    assert headings(swapped) == "heading 2 is 'Base line', not 'Baseline'"
    assert headings("## Problem and user\n") == (
        "heading 2 is 'nothing', not 'Baseline'"
    )
    assert headings(DEFENSE + "## Thanks\n") == "1 headings after the eighth"


def test_a_named_file_that_is_not_there_is_named(
    tmp_path, monkeypatch, capsys
):
    text = DEFENSE + "Also `notes/nowhere.md`, `mine/requests/REQ-M2.md`,\n"
    text += "`factory.toml` and `uv run`.\n"
    make_defended(tmp_path, monkeypatch, text)
    assert named(text) == [
        "reports/factory-final.json",
        "notes/nowhere.md",
        "mine/requests/REQ-M2.md",
        "factory.toml",
    ]
    assert main(["defense"]) == 1
    out = capsys.readouterr().out
    assert "FAIL  notes/defense.md: 4 files named, all here\n" in out
    assert (
        "missing: notes/nowhere.md, mine/requests/REQ-M2.md, factory.toml\n"
        in out
    )


def test_without_a_defense_the_checklist_says_so(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.chdir(tmp_path)
    assert main(["defense"]) == 1
    assert capsys.readouterr().out.startswith(
        "defense checklist\n"
        "  FAIL  notes/defense.md exists\n"
        "        not in this folder: write it, or run the command from the project\n"
        "        folder\n"
    )
