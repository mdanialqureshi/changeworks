"""Day 25: where runs stop, run-by-run pairs, and what is kept."""

import pytest

from changeworks.core.factory.improve import Change, compare, decide, patterns
from changeworks.core.factory.metrics import Summary

LABELS = {"a": "merge", "b": "merge", "c": "stop", "d": "stop"}


def run(name: str, end: str, rounds: int = 1) -> Summary:
    merged = end == "ship: merged"
    return Summary(
        name=name, end=end, implemented=True, merged=merged,
        released=False, decisions=1, rounds=rounds, tokens=100,
    )  # fmt: skip


BASE = [
    run("a", "implement: failed", 2),
    run("b", "implement: failed", 2),
    run("c", "verify: failed"),
    run("d", "ship: failed"),
]


def test_patterns_count_where_runs_stopped_most_frequent_first():
    base = [*BASE, run("e", "ship: merged")]
    assert patterns(base) == [
        ("implement: failed in round 2", 2),
        ("verify: failed", 1),
        ("ship: failed", 1),
    ]


def test_each_run_is_compared_with_its_own_replay_by_its_label():
    new = [
        run("a", "ship: merged", 3),
        run("b", "implement: failed", 3),
        run("c", "verify: failed"),
        run("d", "ship: merged"),
    ]
    assert compare(BASE, new, LABELS) == {
        "better": ["a"],
        "worse": ["d"],
        "same": ["b", "c"],
    }


def test_a_run_without_a_label_or_a_baseline_is_not_compared():
    new = [run("a", "ship: merged"), run("x", "ship: merged")]
    found = compare(BASE, new, {"a": "merge", "x": "merge"})
    assert found == {"better": ["a"], "worse": [], "same": []}


def test_only_mechanism_settings_are_measurable_in_replay():
    assert Change("implement.max_rounds=3").measurable
    assert Change('triage.medium=["exit code"]').measurable
    assert not Change("the triage instruction in other words").measurable
    assert not Change("verify.holdout=false").measurable


@pytest.mark.parametrize(
    ("better", "worse", "said"),
    [
        (["a"], [], "keep"),
        (["a", "b"], ["d"], "revert"),
        (["a"], ["d"], "revert"),
        ([], [], "revert"),
    ],
)
def test_a_change_is_kept_only_if_better_somewhere_and_worse_nowhere(
    better, worse, said
):
    found = {"better": better, "worse": worse, "same": []}
    assert decide(Change("implement.max_rounds=3"), found).startswith(said)


def test_words_are_not_measurable_whatever_the_pairs_say():
    found = {"better": ["a"], "worse": [], "same": []}
    said = decide(Change("the triage instruction in other words"), found)
    assert said.startswith("not measurable in replay")
