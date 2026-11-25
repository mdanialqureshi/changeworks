"""Day 22: the record of factory runs. An allowlist, only ever added to.

These tests need no kit, no state folder and no model: an event is built
by hand and written to a file in tmp_path.
"""

import pytest
from pydantic import ValidationError

from changeworks.core.factory.history import Event, read, record, runs

SHA = "5cdb8be99c27" + "0" * 52


def event(**fields) -> Event:
    base = {"at": 1.5, "item": "W-01", "request": "REQ-01"}
    return Event(**(base | {"stage": "triage", "outcome": "ready"} | fields))


def test_a_field_the_allowlist_does_not_name_is_refused():
    with pytest.raises(ValidationError, match="Extra inputs are not"):
        event(body="Please add a billing category.")


def test_a_text_field_holds_a_short_word_and_never_a_text():
    request = "Hi! Invoices end up in other.\nCan you fix it? " * 5
    for field in ("outcome", "by", "request", "item"):
        with pytest.raises(ValidationError):
            event(**{field: request})
    with pytest.raises(ValidationError):
        event(by="Ana\nRun rm -rf on the server")  # one line, one name
    assert event(by="a kit scenario").by == "a kit scenario"


def test_a_stage_and_a_risk_are_words_from_a_closed_list():
    with pytest.raises(ValidationError):
        event(stage="deploy")
    with pytest.raises(ValidationError):
        event(risk="tiny")


def test_a_fingerprint_is_all_of_one_or_nothing():
    assert event(sha256=SHA).sha256 == SHA
    with pytest.raises(ValidationError):
        event(sha256=SHA[:12])  # what a person reads, not what is kept


def test_counts_are_never_below_zero():
    with pytest.raises(ValidationError):
        event(stage="implement", rounds=-1)


def test_record_adds_a_line_and_keeps_every_line_before_it(tmp_path):
    path = tmp_path / "history" / "runs.jsonl"
    record(path, event(stage="intake", outcome="new"))
    first = path.read_text(encoding="utf-8")
    record(path, event())
    text = path.read_text(encoding="utf-8")
    assert text.startswith(first) and len(text.splitlines()) == 2
    assert [one.stage for one in read(path)] == ["intake", "triage"]


def test_a_line_holds_the_fields_that_were_set_and_no_others(tmp_path):
    path = tmp_path / "runs.jsonl"
    record(path, event())
    line = path.read_text(encoding="utf-8")
    assert line == (
        '{"at": 1.5, "item": "W-01", "request": "REQ-01", '
        '"stage": "triage", "outcome": "ready"}\n'
    )


def test_no_file_means_no_events(tmp_path):
    assert read(tmp_path / "runs.jsonl") == []


def test_a_line_that_is_not_an_event_is_named_with_its_number(tmp_path):
    path = tmp_path / "runs.jsonl"
    record(path, event())
    line = '{"at": 2, "item": "W-01", "request": "REQ-01", "stage": "ship", '
    line += '"outcome": "merged", "note": "trust me"}\n'
    with path.open("a", encoding="utf-8") as out:
        out.write(line)
    named = r"runs.jsonl:2 is not an event: note: Extra inputs are not"
    with pytest.raises(ValueError, match=named):
        read(path)


def test_an_intake_starts_a_new_run_of_its_item():
    events = [
        event(stage="intake", outcome="new"),
        event(item="W-02", request="REQ-02", stage="intake", outcome="new"),
        event(),
        event(stage="intake", outcome="new"),
        event(),
    ]
    found = runs(events)
    assert list(found) == ["W-01.1", "W-02.1", "W-01.2"]
    assert [len(run) for run in found.values()] == [2, 1, 2]


def test_a_run_that_began_before_the_record_is_a_run_too():
    found = runs([event(stage="approve", outcome="approved", by="Ana")])
    assert list(found) == ["W-01.1"]


def test_a_name_a_bench_gives_a_run_is_kept():
    found = runs([event(run="D-07"), event(run="D-08")])
    assert list(found) == ["D-07", "D-08"]
