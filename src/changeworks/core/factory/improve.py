"""Day 25: change the factory only when a replay says it helped.

A change is tried on the bench's copies first. Its runs are paired with
the baseline's, run by run, and each pair is better, worse or the same
by the course's labels. A change is kept only if one run is better and
none is worse; otherwise it is reverted. Either way the decision is
written down. A replay can only see what the scripts react to: a
setting of the factory's mechanism. A reworded prompt is played the same
kit answers, so the replay cannot judge it.
"""

from collections import Counter
from dataclasses import dataclass

from changeworks.core.factory.bench import SETTINGS, verdict
from changeworks.core.factory.metrics import Summary


@dataclass
class Change:
    """What was changed, as `--set` names it, or in words."""

    what: str

    @property
    def measurable(self) -> bool:
        return self.what.partition("=")[0] in SETTINGS


def patterns(runs: list[Summary]) -> list[tuple[str, int]]:
    """Where the runs that did not merge stopped, most frequent first."""
    ends = []
    for run in runs:
        if run.merged:
            continue
        end = run.end
        if end.startswith("implement"):
            end += f" in round {run.rounds}"
        ends.append(end)
    return Counter(ends).most_common()


def compare(base: list[Summary], new: list[Summary],
            labels: dict[str, str]) -> dict[str, list[str]]:  # fmt: skip
    """Each labelled run of both benches: better, worse or the same."""
    before = {run.name: run for run in base}
    found = {"better": [], "worse": [], "same": []}
    for run in new:
        if run.name not in labels or run.name not in before:
            continue
        was = verdict(labels[run.name], before[run.name].merged)
        now = verdict(labels[run.name], run.merged)
        if was == now:
            found["same"].append(run.name)
        elif now == "as labeled":
            found["better"].append(run.name)
        else:
            found["worse"].append(run.name)
    return found


def decide(change: Change, found: dict[str, list[str]]) -> str:
    """keep, revert, or not measurable: one word, and why."""
    if not change.measurable:
        return "not measurable in replay: the scripts give the same answers"
    if found["better"] and not found["worse"]:
        return "keep: better on at least one run, worse on none"
    return "revert: worse on a run, or better on none"
