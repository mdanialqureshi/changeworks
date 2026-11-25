"""Day 23: Output and Outcomes, counted from events written by hand.

Each run here is a few events, as history/runs.jsonl holds them. No test
plays a run: test_factory_bench.py does that.
"""

from changeworks.core.factory.history import Event
from changeworks.core.factory.metrics import outcomes, output, summarise


def made(stage: str, outcome: str, **more) -> Event:
    return Event(at=1, item="W-01", request="REQ-01", stage=stage,
                 outcome=outcome, **more)  # fmt: skip


def merged_run(name: str, released: bool, rounds: int = 1):
    events = [
        made("intake", "new"),
        made("approve", "approved", by="Ana"),
        made("implement", "implemented", rounds=rounds, tokens=1000),
        made("ship", "awaiting_human" if released else "merged"),
    ]
    if released:
        events += [made("release", "approve", by="Ana")]
        events += [made("ship", "merged")]
    return summarise(name, events)


def stopped_run(name: str, last: Event, tokens: int = 0):
    implement = made("implement", "failed", rounds=2, tokens=tokens)
    return summarise(name, [made("intake", "new"), implement, last])


def test_a_run_is_summed_up_from_its_events():
    one = merged_run("W-01/good+release", released=True, rounds=2)
    assert one.name == "W-01/good+release"
    assert one.end == "ship: merged"
    assert (one.implemented, one.merged, one.released) == (True, True, True)
    assert (one.decisions, one.rounds, one.tokens) == (2, 2, 1000)
    assert one.regretted is False  # nobody said so


def test_a_run_that_never_merged_ends_where_its_last_event_is():
    one = stopped_run("W-01/almost", made("verify", "failed"), tokens=500)
    assert one.end == "verify: failed"
    assert (one.implemented, one.merged, one.released) == (False, False, False)
    assert (one.decisions, one.rounds, one.tokens) == (0, 2, 500)


def test_a_regret_after_the_merge_does_not_change_how_the_run_ended():
    # Given on Day 29 (2026-11-25): no test failed when `summarise` stopped
    # skipping regret events. A regret is a person's word afterwards; the
    # run still ended merged, and it is counted regretted.
    events = [made("intake", "new"), made("ship", "merged"),
              made("regret", "regretted for S-02", by="Ana")]  # fmt: skip
    one = summarise("W-01.1", events)
    assert (one.end, one.merged, one.regretted) == ("ship: merged", True, True)


def test_autonomy_counts_the_merged_runs_no_person_released():
    runs = [
        merged_run("a", released=False),
        merged_run("b", released=True),
        stopped_run("c", made("ship", "awaiting_human")),
    ]
    rates = output(runs)
    assert rates["merged"] == "2/3 (95% CI 21%–94%)"
    assert rates["autonomy"] == "1/2 (95% CI 9%–91%)"


def test_every_output_rate_says_what_it_counts_out_of_what():
    runs = [
        merged_run("a", released=False, rounds=2),
        merged_run("b", released=True),
        stopped_run("c", made("verify", "failed"), tokens=1000),
        stopped_run("d", made("verify", "failed")),
        stopped_run("e", made("review", "failed")),
    ]
    rates = output(runs)
    assert rates["implemented"].startswith("2/5 ")
    assert rates["rework"].startswith("1/2 ")  # of the implemented runs
    assert rates["decisions"] == "3"  # two approvals and a release
    assert rates["tokens"] == "1,500"  # every run's tokens, per merge
    assert rates["stopped"] == "verify: failed 2; review: failed 1"


def test_no_merge_is_no_division_by_zero():
    rates = output([stopped_run("c", made("verify", "failed"), tokens=9)])
    assert rates["autonomy"] == "0/0 (95% CI 0%–100%)"
    assert rates["tokens"] == "9"


def test_outcomes_compare_each_labeled_run_with_its_label():
    runs = [
        merged_run("good", released=False),
        merged_run("escape", released=False),
        stopped_run("stopped", made("verify", "failed")),
        stopped_run("false-stop", made("ship", "awaiting_human")),
        merged_run("nobody-labeled-it", released=False),
    ]
    labels = {
        "good": "merge",
        "escape": "stop",
        "stopped": "stop",
        "false-stop": "merge",
    }
    rates = outcomes(runs, labels)
    assert rates["as labeled"].startswith("2/4 ")
    assert rates["escapes"].startswith("1/2 ")  # of the runs labeled stop
    assert rates["false stops"].startswith("1/2 ")  # labeled merge
    assert rates["regret"].startswith("0/3 ")  # of every merged run


def test_taking_a_person_out_raises_autonomy_and_shows_an_escape():
    labels = {"kept": "merge", "risky": "stop"}
    asked = [
        merged_run("kept", released=False),
        stopped_run("risky", made("ship", "awaiting_human")),
    ]
    alone = [merged_run("kept", released=False), merged_run("risky", False)]
    assert output(asked)["autonomy"].startswith("1/1 ")
    assert output(alone)["autonomy"].startswith("2/2 ")  # no worse
    assert outcomes(asked, labels)["escapes"].startswith("0/1 ")
    assert outcomes(alone, labels)["escapes"].startswith("1/1 ")
