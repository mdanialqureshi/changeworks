"""Day 15: what this factory is. Seven stages, and who decides each one.

A software factory is a repeatable workflow for turning a request into a
verified, shipped change. Agents run defined steps; people step in where
the decision needs them. This module is that sentence as data and rules.
"""

from typing import Literal

from pydantic import BaseModel, ConfigDict

ORDER = ("intake", "triage", "spec", "implement", "verify", "review", "ship")
Risk = Literal["low", "medium", "high"]
RISKS: tuple[Risk, ...] = ("low", "medium", "high")  # lowest first


class Stage(BaseModel):
    """One step: who does the work, and when a person decides the result."""

    model_config = ConfigDict(extra="forbid")
    name: str
    by: Literal["agent", "code"]
    person: list[Risk] = []  # at these risk levels a person decides


def problems(stages: list[Stage]) -> list[str]:
    """Every way a stage table breaks the definition. Empty means valid."""
    if [stage.name for stage in stages] != list(ORDER):
        return [f"the stages must be {', '.join(ORDER)}, in that order"]
    table = {stage.name: stage for stage in stages}
    found = []
    if table["verify"].by != "code":
        found.append("verify is done by code: an agent's opinion is review")
    if set(table["spec"].person) != set(RISKS):
        found.append("a person approves every spec, at every risk level")
    if "high" not in table["ship"].person:
        found.append("a person decides every high-risk release")
    return found


def decided_by(stage: Stage, risk: Risk) -> str:
    """Who decides this stage's result for an item of this risk."""
    return "person" if risk in stage.person else stage.by
