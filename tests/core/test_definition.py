import pytest
from pydantic import ValidationError

from changeworks.core.factory.definition import (
    ORDER,
    RISKS,
    Stage,
    decided_by,
    problems,
)

EVERY = list(RISKS)


def table(**changes) -> list[Stage]:
    """A valid stage table, with some rows replaced."""
    rows = {name: {"name": name, "by": "agent"} for name in ORDER}
    rows["intake"]["by"] = rows["verify"]["by"] = rows["ship"]["by"] = "code"
    rows["spec"]["person"] = EVERY
    rows["ship"]["person"] = ["medium", "high"]
    for name, change in changes.items():
        rows[name].update(change)
    return [Stage.model_validate(row) for row in rows.values()]


def test_the_seven_stages_in_order_are_a_valid_factory():
    assert len(ORDER) == 7
    assert problems(table()) == []


def test_a_missing_or_misplaced_stage_is_the_only_problem_reported():
    without_verify = [stage for stage in table() if stage.name != "verify"]
    order = "intake, triage, spec, implement, verify, review, ship"
    assert problems(without_verify) == [
        f"the stages must be {order}, in that order"
    ]
    assert len(problems(list(reversed(table())))) == 1


def test_verify_may_not_be_left_to_an_agent():
    found = problems(table(verify={"by": "agent"}))
    assert found == ["verify is done by code: an agent's opinion is review"]


def test_a_person_approves_every_spec():
    found = problems(table(spec={"person": ["medium", "high"]}))
    assert found == ["a person approves every spec, at every risk level"]


def test_a_person_decides_every_high_risk_release():
    found = problems(table(ship={"person": ["medium"]}))
    assert found == ["a person decides every high-risk release"]
    assert problems(table(ship={"person": ["high"]})) == []


def test_every_broken_rule_is_reported_not_only_the_first():
    broken = table(verify={"by": "agent"}, ship={"person": []})
    assert len(problems(broken)) == 2


def test_who_decides_depends_on_the_risk_of_the_item():
    ship = table()[-1]
    assert decided_by(ship, "low") == "code"
    assert decided_by(ship, "high") == "person"


def test_a_stage_takes_no_unknown_key_and_no_unknown_worker():
    with pytest.raises(ValidationError):
        Stage(name="verify", by="code", skip=True)
    with pytest.raises(ValidationError):
        Stage(name="ship", by="nobody")
