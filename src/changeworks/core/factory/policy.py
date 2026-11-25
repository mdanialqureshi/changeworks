"""Day 27: what each stage may do, and how much the factory does alone.

Every row of PERMISSIONS names what a stage reads, writes and runs, and
tests/test_policy.py checks each row against the code that does it. The
autonomy level is earned by merges nobody regretted and lost by one
regret. It changes the ship row a release is decided with, nothing else.
"""

from typing import NamedTuple

from pydantic import BaseModel, ConfigDict, Field

from changeworks.core.factory.definition import RISKS, Stage
from changeworks.core.factory.history import Event


class Permission(NamedTuple):
    reads: str
    writes: str
    runs: str


PERMISSIONS = {
    "intake": Permission("the inbox folders", "state/items/", "nothing"),
    "triage": Permission("one request, fenced", "the item", "a model, no tools"),
    "spec": Permission("the item's request", "state/specs/", "a model, no tools"),
    "implement": Permission("its worktree", "its worktree, one branch",
                            "the harness, jailed in the worktree"),
    "verify": Permission("a clean checkout", "state/evidence/",
                         "the spec's checks and the holdout, no model"),
    "review": Permission("spec, diff, results", "state/evidence/",
                         "a model, no tools"),
    "ship": Permission("evidence, a person's word", "main, by ship.merge",
                       "git merge --ff-only"),
}  # fmt: skip


class Autonomy(BaseModel):
    """[autonomy] in factory.toml. 0: the stage table decides alone."""

    model_config = ConfigDict(extra="forbid")
    earn: int = Field(default=0, ge=0)  # clean merges that earn level 2


EARNED = {1: ("low",), 2: ("low", "medium")}  # ships on evidence alone


def level(events: list[Event], earn: int) -> tuple[int, int]:
    """The level, and the merges since the last regret that count for it."""
    clean = 0
    for event in events:
        if event.stage == "regret":
            clean = 0
        elif event.stage == "ship" and event.outcome == "merged":
            clean += 1
    return (2 if clean >= earn else 1), clean


def people(row: Stage, at: int) -> Stage:
    """The ship row, with every risk put back that the level has not earned."""
    back = [risk for risk in RISKS if risk not in EARNED[at]]
    person = [risk for risk in RISKS if risk in row.person or risk in back]
    return row.model_copy(update={"person": person})
