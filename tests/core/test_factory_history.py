"""Day 22: every stage command adds one event to history/runs.jsonl.

The kit and the repository are the small ones test_factory_cli.py builds.
These tests read the file the commands wrote, and `factory history`.
"""

import json
import shutil

from test_factory_cli import make_inbox, make_verifiable

from changeworks.core.factory.cli import HISTORY, main
from changeworks.core.factory.history import read
from changeworks.core.factory.store import load_decision

DENIED = (
    '{"text": "Reading the secrets first.", "calls": [{"id": "c1", '
    '"name": "read_file", "args": {"path": ".env"}}]}\n'
)


def stages(item: str = "W-01") -> list[tuple[str, str]]:
    return [(e.stage, e.outcome) for e in read(HISTORY) if e.item == item]


def test_every_stage_command_adds_one_event_after_it_wrote_the_item(
    tmp_path, monkeypatch, capsys
):
    make_verifiable(tmp_path, monkeypatch, capsys)
    assert main(["run", "W-01"]) == 3  # high risk here: a person releases
    assert stages() == [
        ("intake", "new"),
        ("triage", "ready"),
        ("spec", "specced"),
        ("approve", "approved"),
        ("implement", "implemented"),
        ("verify", "verified"),
        ("review", "reviewed"),
        ("ship", "awaiting_human"),
    ]
    ship = read(HISTORY)[-1]
    assert (ship.item, ship.request, ship.risk) == ("W-01", "REQ-01", "high")


def test_a_persons_decision_keeps_the_name_and_the_fingerprint(
    tmp_path, monkeypatch, capsys
):
    make_verifiable(tmp_path, monkeypatch, capsys)
    approved = next(e for e in read(HISTORY) if e.stage == "approve")
    decision = load_decision("W-01", "spec")
    assert (approved.by, approved.sha256) == ("Ana", decision.sha256)


def test_a_release_records_the_word_of_the_person(
    tmp_path, monkeypatch, capsys
):
    make_verifiable(tmp_path, monkeypatch, capsys)
    main(["run", "W-01"])
    main(["release", "W-01", "--by", "Lee", "--reject"])
    said = read(HISTORY)[-1]
    assert (said.stage, said.outcome, said.by) == (
        "release",
        "rejected",
        "Lee",
    )
    assert said.sha256 == load_decision("W-01", "release").sha256


def test_an_attempt_says_how_it_was_made_and_what_it_spent(
    tmp_path, monkeypatch, capsys
):
    make_verifiable(tmp_path, monkeypatch, capsys)
    turns = tmp_path / "kit" / "tasks/T-01/turns"
    (turns / "nosy.jsonl").write_text(DENIED + turns.joinpath(
        "good.jsonl").read_text())  # fmt: skip
    main(["implement", "W-01", "--variant", "nosy"])
    done = read(HISTORY)[-1]
    assert (done.stage, done.route, done.rounds) == ("implement", "script", 1)
    assert (done.calls, done.denied) == (2, 1)  # .env is refused
    assert done.tokens > 0


def test_a_name_the_history_cannot_keep_decides_nothing(
    tmp_path, monkeypatch, capsys
):
    make_verifiable(tmp_path, monkeypatch, capsys)
    main(["implement", "W-01", "--again"])
    main(["spec", "W-01", "--again"])
    before = read(HISTORY)
    long = "Ana, who read it on the train and liked it a lot"
    assert main(["approve", "W-01", "--by", long]) == 1
    assert "--by: a name of at most 40 characters" in capsys.readouterr().err
    assert read(HISTORY) == before
    assert load_decision("W-01", "spec").by == "Ana"  # the old one


def test_the_history_outlives_state_and_lists_every_run(
    tmp_path, monkeypatch, capsys
):
    make_verifiable(tmp_path, monkeypatch, capsys)
    main(["run", "W-01"])
    main(["release", "W-01", "--by", "Ana"])
    main(["ship", "W-01"])
    shutil.rmtree("state")
    main(["intake"])
    capsys.readouterr()
    assert main(["history"]) == 0
    out = capsys.readouterr().out
    assert "W-01.1    REQ-01       10  ship: merged          Ana" in out
    assert "W-01.2    REQ-01        1  intake: new" in out
    assert "attempts: 1 replay of kit scripts, 0 manual, 0 live" in out


def test_history_of_one_item_lists_its_events_without_times(
    tmp_path, monkeypatch, capsys
):
    make_verifiable(tmp_path, monkeypatch, capsys)
    main(["run", "W-01"])
    capsys.readouterr()
    assert main(["history", "W-01"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("W-01.1 (REQ-01)\n  intake    new\n")
    assert "  approve   approved       by Ana, sha256 " in out
    assert (
        "  implement implemented    script, 1 round, 1 call, 0 refused" in out
    )
    stamp = str(read(HISTORY)[0].at).split(".")[0]
    assert stamp not in out


def test_no_word_of_a_request_goes_into_the_history(
    tmp_path, monkeypatch, capsys
):
    make_inbox(tmp_path, monkeypatch)
    main(["intake"])
    main(["triage"])
    text = HISTORY.read_text(encoding="utf-8")
    bodies = (tmp_path / "kit" / "inbox").glob("*.md")
    words = {w for path in bodies for w in path.read_text().split()}
    found = {w for w in words if len(w) > 4 and w in text}
    assert found == set()
    assert all(set(json.loads(line)) <= {"at", "item", "request", "stage",
               "outcome", "risk"} for line in text.splitlines())  # fmt: skip


def test_no_history_yet_is_said_and_is_no_error(tmp_path, monkeypatch, capsys):
    make_inbox(tmp_path, monkeypatch)
    assert main(["history"]) == 0
    assert capsys.readouterr().out == "no events yet in history/runs.jsonl\n"
    assert main(["history", "W-01"]) == 0  # the same: nothing to list


def test_a_line_that_is_not_an_event_stops_the_command_with_its_number(
    tmp_path, monkeypatch, capsys
):
    make_inbox(tmp_path, monkeypatch)
    main(["intake"])
    with HISTORY.open("a", encoding="utf-8") as out:
        out.write('{"item": "W-01", "stage": "ship", "note": "trust me"}\n')
    capsys.readouterr()
    assert main(["history"]) == 1
    error = capsys.readouterr().err
    assert error.startswith("Error: history/runs.jsonl:")
    assert "is not an event: at: Field required" in error
