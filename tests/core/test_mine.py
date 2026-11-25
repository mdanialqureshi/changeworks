"""My own tests: cases the given tests of Days 22-27 do not cover."""

from changeworks.core.factory.history import Event, runs
from changeworks.core.factory.metrics import outcomes, summarise
from changeworks.core.factory.policy import level


def event(item: str, stage: str, outcome: str) -> Event:
    return Event(at=1, item=item, request="REQ-01", stage=stage,
                 outcome=outcome)  # fmt: skip


def test_a_ship_that_waits_or_fails_earns_no_level():
    events = [event("W-01", "ship", "awaiting_human"),
              event("W-03", "ship", "failed")]  # fmt: skip
    assert level(events, 1) == (1, 0)


def test_two_regrets_of_one_merge_count_one_regretted_run():
    run = [event("W-02", "ship", "merged"),
           event("W-02", "regret", "regretted for S-02"),
           event("W-02", "regret", "regretted for S-05")]  # fmt: skip
    found = [summarise("W-02.1", run)]
    assert outcomes(found, {})["regret"].startswith("1/1 ")


def test_runs_of_two_items_are_counted_apart():
    events = [event("W-01", "intake", "new"),
              event("W-03", "intake", "new"),
              event("W-01", "intake", "new")]  # fmt: skip
    assert list(runs(events)) == ["W-01.1", "W-03.1", "W-01.2"]
