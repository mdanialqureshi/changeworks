"""Day 8: goals. Done is decided by evidence, never by the model's word.

A goal is an end state, the evidence that proves it and the constraints
the change must respect. The harness checks all three in the workspace.
"""

import tomllib
from dataclasses import dataclass, field
from fnmatch import fnmatch
from pathlib import Path

from pydantic import BaseModel, ConfigDict

from changeworks.core.harness.repo import changed_lines, lost_tests
from changeworks.core.harness.tools import ToolError, execute

REFUSAL = "You said the task is finished, but the goal is not met. Fix it."


class Check(BaseModel):
    """One piece of evidence: a command and what it must show."""

    model_config = ConfigDict(extra="forbid")
    name: str
    command: str
    expect_exit: int = 0
    must_contain: str = ""
    timeout_s: float = 60


class Constraints(BaseModel):
    """What the change may touch. An empty list or 0 means no limit."""

    model_config = ConfigDict(extra="forbid")
    only_touch: list[str] = []
    must_not_touch: list[str] = []
    max_changed_lines: int = 0
    tests_must_not_shrink: bool = False


class Goal(BaseModel):
    """An end state, the evidence for it and the constraints on the way."""

    model_config = ConfigDict(extra="forbid")
    id: str
    end_state: str
    evidence: list[Check]
    constraints: Constraints = Constraints()


def load_goal(path: Path) -> Goal:
    """Read a goal file (TOML). A misspelled key is an error."""
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    return Goal.model_validate(data)


def missing(check: Check, workspace: Path) -> str:
    """Run one evidence command. "" when it shows what it must show."""
    try:
        code, output = execute(workspace, check.command, check.timeout_s)
    except ToolError as err:
        return f"{err.code}: {err.detail}"
    if code != check.expect_exit:
        return f"exit code {code}, expected {check.expect_exit}\n{output}"
    if check.must_contain not in output:
        return f"the output lacks {check.must_contain!r}\n{output}"
    return ""


def broken(limits: Constraints, workspace: Path) -> list[str]:
    """Every constraint the change breaks. An empty list means none."""
    changed, problems = changed_lines(workspace), []
    for path in changed:
        allowed = any(fnmatch(path, rule) for rule in limits.only_touch)
        if limits.only_touch and not allowed:
            problems.append(f"only_touch: {path} is not an allowed path")
        if any(fnmatch(path, rule) for rule in limits.must_not_touch):
            problems.append(f"must_not_touch: {path} was changed")
    total, limit = sum(changed.values()), limits.max_changed_lines
    if 0 < limit < total:
        problems.append(f"max_changed_lines: {total} changed, limit {limit}")
    if limits.tests_must_not_shrink:
        for name in lost_tests(workspace):
            problems.append(f"tests_must_not_shrink: {name} was removed")
    return problems


@dataclass
class GoalReport:
    """What the evidence and the constraints say about one workspace."""

    goal: str
    checks: list[tuple[str, str]] = field(default_factory=list)

    @property
    def failed(self) -> list[str]:
        return [f"{what}: {why}" for what, why in self.checks if why]

    @property
    def ok(self) -> bool:
        return not self.failed

    @property
    def message(self) -> str:
        """The reason when the goal is met, else what the model is told."""
        if self.ok:
            return f"goal {self.goal} met: {len(self.checks)} checks passed"
        problems = [f"- {line}" for line in self.failed]
        return "\n".join([f"goal {self.goal} is not met:", *problems, REFUSAL])


def evaluate_goal(goal: Goal, workspace: Path) -> GoalReport:
    """Check every piece of evidence, then every constraint."""
    report = GoalReport(goal.id)
    for check in goal.evidence:
        problem = missing(check, workspace)
        report.checks.append((f"evidence: {check.name}", problem))
    problems = broken(goal.constraints, workspace)
    report.checks += [("constraint", problem) for problem in problems]
    if not problems:
        report.checks.append(("constraints: all hold", ""))
    return report
