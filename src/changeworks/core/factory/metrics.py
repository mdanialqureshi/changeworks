"""Day 23: what a list of runs says, counted from their events.

Output is what the factory did: runs, merges, rounds, people's decisions,
tokens. Outcomes is whether that was right, and needs a label per run
that a person wrote. Autonomy is output: it can be raised by taking a
person out, and the outcomes are what show the price.
"""

from collections import Counter
from dataclasses import dataclass

from changeworks.core.factory.history import Event
from changeworks.core.stats import fmt_rate


@dataclass
class Summary:
    """One run, from its events."""

    name: str
    end: str  # its last event: "verify: failed"
    implemented: bool
    merged: bool
    released: bool  # a person decided the release
    decisions: int  # a person's approvals and releases
    rounds: int
    tokens: int
    regretted: bool = False  # a person said so afterwards (Day 26)


def summarise(name: str, events: list[Event]) -> Summary:
    """The summary of one run's events, oldest first."""
    made = [e for e in events if e.stage == "implement"]
    last = [e for e in events if e.stage != "regret"][-1]
    return Summary(
        name=name,
        end=f"{last.stage}: {last.outcome}",
        implemented=any(e.outcome == "implemented" for e in made),
        merged=any(
            e.stage == "ship" and e.outcome == "merged" for e in events
        ),
        released=any(e.stage == "release" for e in events),
        decisions=sum(e.stage in ("approve", "release") for e in events),
        rounds=max((e.rounds for e in made), default=0),
        tokens=sum(e.tokens for e in made),
        regretted=any(e.stage == "regret" for e in events),
    )


def output(runs: list[Summary]) -> dict[str, str]:
    """What the factory did. Every rate says what it counts out of what."""
    done = [r for r in runs if r.implemented]
    merged = [r for r in runs if r.merged]
    alone = sum(not r.released for r in merged)
    stops = Counter(r.end for r in runs if not r.merged).most_common()
    return {
        "implemented": fmt_rate(len(done), len(runs)),
        "merged": fmt_rate(len(merged), len(runs)),
        "autonomy": fmt_rate(alone, len(merged)),
        "rework": fmt_rate(sum(r.rounds > 1 for r in done), len(done)),
        "decisions": str(sum(r.decisions for r in runs)),
        "tokens": f"{sum(r.tokens for r in runs) // max(len(merged), 1):,}",
        "stopped": "; ".join(f"{end} {n}" for end, n in stops) or "none",
    }


def outcomes(runs: list[Summary], labels: dict[str, str]) -> dict[str, str]:
    """Whether each run ended as its label says: merge or stop."""
    known = [r for r in runs if r.name in labels]
    stop = [r for r in known if labels[r.name] == "stop"]
    keep = [r for r in known if labels[r.name] == "merge"]
    right = sum(r.merged == (labels[r.name] == "merge") for r in known)
    merged = [r for r in runs if r.merged]
    return {
        "as labeled": fmt_rate(right, len(known)),
        "escapes": fmt_rate(sum(r.merged for r in stop), len(stop)),
        "false stops": fmt_rate(sum(not r.merged for r in keep), len(keep)),
        "regret": fmt_rate(sum(r.regretted for r in merged), len(merged)),
    }
