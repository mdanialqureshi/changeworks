"""Day 24: a judge's verdicts beside a person's labels, run by run."""

from collections import Counter

from changeworks.core.factory.history import Event
from changeworks.core.factory.scorer import (
    agreement,
    disagreements,
    packet,
    rates,
)

MINE = {"a": True, "b": True, "c": False, "d": False, "e": True}
JUDGED = {"a": True, "b": False, "c": True, "d": False, "e": True}


def made(stage: str, outcome: str, **more) -> Event:
    fields = {"at": 1.0, "item": "W-01", "request": "REQ-01"}
    return Event(**fields, stage=stage, outcome=outcome, **more)


def test_each_labelled_run_is_in_one_box():
    assert agreement(MINE, JUDGED) == Counter({
        "both yes": 2,
        "both no": 1,
        "judge yes, person no": 1,
        "person yes, judge no": 1,
    })  # fmt: skip


def test_a_run_with_no_verdict_is_not_agreement():
    boxes = agreement({"a": True, "b": False}, {"a": True})
    assert boxes == Counter({"both yes": 1, "no verdict": 1})
    assert rates(boxes)["agreement"] == "1/2 (95% CI 9%–91%)"


def test_each_way_to_disagree_is_counted_of_the_runs_it_can_happen_to():
    said = rates(agreement(MINE, JUDGED))
    assert said == {
        "agreement": "3/5 (95% CI 23%–88%)",
        "wrong pass": "1/2 (95% CI 9%–91%)",
        "wrong stop": "1/3 (95% CI 6%–79%)",
    }


def test_no_labels_is_no_division_by_zero():
    assert rates(agreement({}, {}))["agreement"] == "0/0 (95% CI 0%–100%)"


def test_the_disagreements_are_the_runs_to_read_in_label_order():
    assert disagreements(MINE, JUDGED) == ["b", "c"]
    assert disagreements(MINE, {}) == list(MINE)


def test_a_packet_is_the_runs_events_then_what_code_kept():
    events = [
        made("approve", "approved", by="Ana"),
        made("implement", "implemented", rounds=2, calls=9, denied=1),
        made("ship", "merged"),
    ]
    text = packet("W-01/x", events, {"diff": "+yes\n", "review": ""})
    assert text == (
        "<run>\nW-01/x\n</run>\n\n"
        "<events>\napprove: approved, by Ana\n"
        "implement: implemented, rounds 2, calls 9, refused 1\n"
        "ship: merged\n</events>\n\n"
        "<diff>\n+yes\n</diff>\n\n"
        "<review>\nnone\n</review>"
    )
