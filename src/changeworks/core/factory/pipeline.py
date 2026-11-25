"""Day 21: the stages as one line. `factory run W-NN` walks it.

The pipeline decides nothing. It reads an item's status, runs the stage
that comes next, and stops where a stage stops or a person is needed.
What it knows is on disk, in the item's status: run it again and it goes
on from there.
"""

from collections.abc import Callable

# The stage that takes an item on from each status. A status that is
# not here ends the walk: the item is done, stopped, or a person's turn.
NEXT = {
    "new": "triage",
    "ready": "spec",
    "approved": "implement",
    "implemented": "verify",
    "verified": "review",
    "reviewed": "ship",
    "awaiting_human": "ship",  # a release decision may have come since
}
# What a person does where the walk waits for one.
PERSON = {
    "specced": (
        "read state/specs/{id}.toml, then "
        "`factory approve {id} --by YOUR-NAME`"
    ),
    "awaiting_human": (
        "read state/evidence/{id}.json, then "
        "`factory release {id} --by YOUR-NAME` (or add --reject)"
    ),
}
MERGED, STOPPED, WAITS = 0, 1, 3  # exit codes of `factory run` and `ship`


def walk(status: Callable[[], str], stages: dict[str, Callable]) -> list[str]:
    """Run the next stage, then the next. Returns the stages that ran.

    A stage runs once in a walk: an item that is still where a stage
    left it (awaiting a person, say) ends the walk.
    """
    done = []
    while (stage := NEXT.get(status())) is not None and stage not in done:
        stages[stage]()
        done.append(stage)
    return done


def exit_code(status: str) -> int:
    """0 only when the change is merged; 3 when a person decides next."""
    if status == "merged":
        return MERGED
    return WAITS if status in PERSON else STOPPED
