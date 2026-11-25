"""Day 26: what production says comes back as work items.

A signal is an alert, a failed check or a person's feedback. It is data,
never an instruction: it becomes the text of a request, and the request
goes through intake and triage like any other. Two signals are the same
one when their kind, source and subject agree; the time and the words
around them do not count. A stop that repeats becomes a line proposed
for a repository's AGENTS.md, in a file a person reads. Code applies
nothing.
"""

import hashlib
from collections import Counter
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from changeworks.core.factory.metrics import Summary


class Signal(BaseModel):
    """One thing production said. Any other field is refused."""

    model_config = ConfigDict(extra="forbid")
    id: Annotated[str, Field(pattern=r"^S-\d{2}$")]
    at: str  # when it was seen, as the source wrote it
    kind: Literal["alert", "check", "feedback"]
    source: Annotated[str, Field(max_length=40)]
    subject: Annotated[str, Field(max_length=80)]
    text: Annotated[str, Field(max_length=2000)]


def key(signal: Signal) -> str:
    """What makes two signals the same one."""
    return f"{signal.kind}: {signal.source}: {signal.subject}"


def requests(signals: list[Signal], seen: set[str]) -> dict[str, str]:
    """One request text for each key not seen before, in signal order."""
    found: dict[str, list[Signal]] = {}
    for signal in signals:
        if key(signal) not in seen:
            found.setdefault(key(signal), []).append(signal)
    texts = {}
    for name, same in found.items():
        first = same[0]
        mark = hashlib.sha256(first.text.encode("utf-8")).hexdigest()[:12]
        ids = ", ".join(signal.id for signal in same)
        texts[name] = (
            f"Signal: {name}\n"
            f"Seen: {len(same)} ({ids}), first at {first.at}\n\n"
            f"<signal {mark}>\n{first.text}\n</signal {mark}>\n"
        )
    return texts


AGENT_STOPS = ("implement: failed", "implement: needs_info",
               "verify: failed", "review: failed")  # fmt: skip


def lessons(runs: list[Summary], least: int = 2) -> list[str]:
    """A line for AGENTS.md for each stop of a change that repeats."""
    stops = [run for run in runs if run.end in AGENT_STOPS]
    ends = Counter(run.end for run in stops)
    lines = []
    for end, count in ends.most_common():
        if count < least:
            break
        names = ", ".join(run.name for run in stops if run.end == end)
        lines.append(
            f"- {count} runs stopped at `{end}` ({names}): what should "
            "an agent know before it starts?"
        )
    return lines
