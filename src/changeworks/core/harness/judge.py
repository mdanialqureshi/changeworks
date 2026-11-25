"""Day 10: a judge. A second reader with its own context and a rubric.

Checks prove what a command can prove. A judge reads the change for what
no command checks. It is shown the task, the diff and the check results,
and nothing the worker said. Code turns its answers into the decision.
"""

import tomllib
from pathlib import Path
from typing import Protocol

from pydantic import BaseModel, ConfigDict

from changeworks.core.harness.hooks import HookResult
from changeworks.core.harness.model import Request
from changeworks.core.harness.repo import changes

JUDGE_SYSTEM = (
    "You review one change to a small Python project. Answer every row of "
    "the rubric with pass or fail and one sentence that names what you saw. "
    "Judge only what the task, the diff and the check results show."
)
OBJECTION = "The checks pass, but the reviewer objects. Fix this."


class Criterion(BaseModel):
    """One row of a rubric: a question with a pass or fail answer."""

    model_config = ConfigDict(extra="forbid")
    id: str
    question: str


class Rubric(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    criteria: list[Criterion]


class Finding(BaseModel):
    criterion: str
    passed: bool
    why: str


class Verdict(BaseModel):
    """A judge's answers. `files` says which change they were given for."""

    findings: list[Finding] = []
    files: list[str] = []


class JudgeSettings(BaseModel):
    """[judge] in harness.toml."""

    model_config = ConfigDict(extra="forbid")
    enabled: bool = False
    rubric: str = "rubrics/change-quality.toml"


class Judge(Protocol):
    rubric: Rubric

    def judge(self, request: Request) -> Verdict: ...


def load_rubric(path: Path) -> Rubric:
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    return Rubric.model_validate(data)


def judge_packet(rubric: Rubric, task: str, diff: str, checks: str) -> Request:
    """All the judge is shown: the rubric, the task, the diff, the checks."""
    rows = [f"- {row.id}: {row.question}" for row in rubric.criteria]
    system = "\n".join([JUDGE_SYSTEM, f"Rubric {rubric.id}:", *rows])
    parts = [("task", task), ("diff", diff), ("check_results", checks)]
    tagged = [f"<{name}>\n{text.strip()}\n</{name}>" for name, text in parts]
    content = "\n\n".join(tagged)
    return Request(system, [], [{"role": "user", "content": content}])


class RecordedJudge:
    """Plays back recorded verdicts in order. Keeps what it was shown."""

    def __init__(self, rubric: Rubric, verdicts: list[Verdict]) -> None:
        self.rubric = rubric
        self.verdicts = list(verdicts)
        self.requests: list[Request] = []

    def judge(self, request: Request) -> Verdict:
        """The next verdict, if it was recorded for the files in this diff."""
        self.requests.append(request)
        if len(self.requests) > len(self.verdicts):
            return Verdict()
        verdict = self.verdicts[len(self.requests) - 1]
        lines = request.messages[0]["content"].splitlines()
        seen = [
            x.split(" b/")[-1] for x in lines if x.startswith("diff --git")
        ]
        return verdict if sorted(seen) == sorted(verdict.files) else Verdict()


def objections(rubric: Rubric, verdict: Verdict) -> list[str]:
    """The rubric rows a verdict does not pass. No answer is a fail."""
    answers = {finding.criterion: finding for finding in verdict.findings}
    problems = []
    for row in rubric.criteria:
        finding = answers.get(row.id)
        if finding is None:
            problems.append(f"{row.id}: the judge gave no answer")
        elif not finding.passed:
            problems.append(f"{row.id}: {finding.why}")
    return problems


def second_opinion(
    judge: Judge, task: str, workspace: Path, checks: str
) -> tuple[dict, HookResult]:
    """Show the judge the change. Code decides from its answers.

    Returns what belongs in the log (what the judge was shown and what it
    answered) and the result that decides "done".
    """
    request = judge_packet(judge.rubric, task, changes(workspace), checks)
    verdict = judge.judge(request)
    logged = {"shown": request.messages[0]["content"], **verdict.model_dump()}
    problems = [f"- {line}" for line in objections(judge.rubric, verdict)]
    if not problems:
        passed = f"{checks}; the judge passed every rubric row"
        return logged, HookResult(True, passed)
    message = "\n".join(["the judge objects:", *problems, OBJECTION])
    return logged, HookResult(False, message)
