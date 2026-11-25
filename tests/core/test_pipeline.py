"""Day 21: the walk from stage to stage. No files, no git: a status."""

from changeworks.core.factory.definition import ORDER
from changeworks.core.factory.pipeline import (
    MERGED,
    NEXT,
    PERSON,
    STOPPED,
    WAITS,
    exit_code,
    walk,
)

AFTER = {
    "triage": "ready",
    "spec": "specced",
    "implement": "implemented",
    "verify": "verified",
    "review": "reviewed",
    "ship": "merged",
}


class Item:
    """A status that the fake stages move, and a list of what ran."""

    def __init__(self, status: str, after: dict[str, str] = AFTER):
        self.status, self.after = status, after

    def now(self) -> str:
        return self.status

    def stages(self) -> dict:
        def stage(name: str):
            return lambda: setattr(self, "status", self.after[name])

        return {name: stage(name) for name in AFTER}


def test_a_new_item_walks_to_the_first_decision_of_a_person():
    item = Item("new")
    assert walk(item.now, item.stages()) == ["triage", "spec"]
    assert item.status == "specced"  # no stage is next: a person is


def test_an_approved_item_walks_to_the_merge():
    item = Item("approved")
    done = walk(item.now, item.stages())
    assert done == ["implement", "verify", "review", "ship"]
    assert item.status == "merged"


def test_a_stage_that_fails_ends_the_walk_there():
    item = Item("approved", {**AFTER, "verify": "failed"})
    assert walk(item.now, item.stages()) == ["implement", "verify"]
    assert item.status == "failed"


def test_an_item_that_waits_for_a_release_is_asked_once_a_walk():
    item = Item("reviewed", {**AFTER, "ship": "awaiting_human"})
    assert walk(item.now, item.stages()) == ["ship"]
    assert walk(item.now, item.stages()) == ["ship"]  # again
    assert item.status == "awaiting_human"


def test_the_walk_goes_on_from_whatever_the_status_is():
    item = Item("verified")
    assert walk(item.now, item.stages()) == ["review", "ship"]


def test_a_stopped_or_finished_item_runs_no_stage():
    for status in ("merged", "failed", "needs_info", "rejected", "duplicate"):
        item = Item(status)
        assert walk(item.now, item.stages()) == []


def test_every_stage_but_intake_is_somebodys_next_and_in_order():
    assert list(dict.fromkeys(NEXT.values())) == list(ORDER[1:])


def test_the_exit_code_is_zero_only_for_a_merge():
    assert exit_code("merged") == MERGED == 0
    assert [exit_code(status) for status in PERSON] == [WAITS, WAITS]
    assert WAITS not in (0, 1, 2)  # 2 is argparse's "you typed it wrong"
    for status in ("failed", "needs_info", "reviewed", "new"):
        assert exit_code(status) == STOPPED == 1


def test_the_text_for_a_person_names_the_file_and_the_command():
    spec = PERSON["specced"].format(id="W-03")
    assert "state/specs/W-03.toml" in spec
    assert "`factory approve W-03 --by YOUR-NAME`" in spec
    release = PERSON["awaiting_human"].format(id="W-03")
    assert "state/evidence/W-03.json" in release
    assert "`factory release W-03 --by YOUR-NAME`" in release
