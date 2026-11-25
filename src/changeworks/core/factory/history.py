"""Day 22: a record of every factory run, one line per event, only added.

An event is an allowlist: these fields and no others, each a short word,
a count or a SHA-256. A request, a diff or a model's answer has no field
to go into. The file is not under state/: `rm -rf state` leaves it.
"""

import json
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

Word = Annotated[str, Field(max_length=40, pattern=r"^[\w .,'#:/+-]*$")]
Count = Annotated[int, Field(ge=0)]
Sha256 = Annotated[str, Field(pattern=r"^([0-9a-f]{64})?$")]
Step = Literal[
    "intake", "triage", "spec", "approve", "implement",
    "verify", "review", "release", "ship", "regret",
]  # fmt: skip


class Event(BaseModel):
    """What one stage, or one person, did to one item."""

    model_config = ConfigDict(extra="forbid")
    at: float  # seconds since 1970
    item: Word
    request: Word  # REQ-01: its name, never its text
    stage: Step
    outcome: Word  # the item's status afterwards, or a person's word
    by: Word = ""  # the name typed after --by; nobody checks it
    risk: Literal["", "low", "medium", "high"] = ""
    route: Literal["", "script", "manual", "live"] = ""
    rounds: Count = 0
    calls: Count = 0  # the implementer's tool calls
    denied: Count = 0  # of those, refused by the harness
    tokens: Count = 0  # an estimate, as on Day 9
    sha256: Sha256 = ""  # of the text it was about
    run: Word = ""  # a name a bench gives the run (Day 23)


def record(path: Path, event: Event) -> None:
    """Add one line at the end of the file. No line is ever changed."""
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(event.model_dump(exclude_defaults=True))
    with path.open("a", encoding="utf-8") as out:
        out.write(line + "\n")


def read(path: Path) -> list[Event]:
    """Every event, oldest first. A line that is not an event is an error."""
    if not path.is_file():
        return []
    events = []
    lines = path.read_text(encoding="utf-8").splitlines()
    for number, line in enumerate(lines, start=1):
        try:
            events.append(Event.model_validate_json(line))
        except ValidationError as err:
            one = err.errors()[0]
            where = ".".join(str(part) for part in one["loc"]) or "line"
            raise ValueError(
                f"{path}:{number} is not an event: {where}: {one['msg']}"
            ) from None
    return events


def runs(events: list[Event]) -> dict[str, list[Event]]:
    """The events of each run: W-01.1, W-01.2, or a bench's name.

    An intake starts a new run of its item, as does its first event.
    """
    count: dict[str, int] = {}
    found: dict[str, list[Event]] = {}
    for event in events:
        if event.stage == "intake" or event.item not in count:
            count[event.item] = count.get(event.item, 0) + 1
        name = event.run or f"{event.item}.{count[event.item]}"
        found.setdefault(name, []).append(event)
    return found
