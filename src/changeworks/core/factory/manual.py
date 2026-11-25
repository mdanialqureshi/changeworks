"""Day 30: a person in a model's place, and in a runner's place.

On the manual route the factory calls nothing. A stage that would ask a
model writes the exact text a model would be sent to a file and stops;
a person writes the answer, and the stage, run again, reads it through
the interface a model has. What comes after (the closed shapes, the
risk floor, the approval, the evidence, the review) does not know who
answered, so it holds on this route as on the others.
"""

from dataclasses import dataclass
from pathlib import Path

from pydantic import ValidationError

from changeworks.core.harness.judge import Rubric, Verdict
from changeworks.core.harness.model import Request, Turn
from changeworks.core.harness.repo import git
from changeworks.core.harness.runner import RunReport


class Waiting(Exception):
    """A person has not answered yet. The command ends with exit code 3."""


@dataclass
class Asked:
    """A model's place, filled by a person: one file each way."""

    ask: Path  # what a model would be sent
    answer: Path  # what the person writes
    rubric: Rubric | None = None  # a reviewer's rows

    def read(self, request: Request) -> str:
        """The person's answer, or the question written down and a stop."""
        if self.answer.is_file():
            return self.answer.read_text(encoding="utf-8")
        text = f"{request.system}\n\n{request.messages[0]['content']}\n"
        self.ask.parent.mkdir(parents=True, exist_ok=True)
        self.ask.write_text(text, encoding="utf-8")
        raise Waiting(f"asked: {self.ask}; answer in {self.answer}")

    def complete(self, request: Request) -> Turn:
        return Turn(text=self.read(request))

    def judge(self, request: Request) -> Verdict:
        try:
            return Verdict.model_validate_json(self.read(request))
        except ValidationError as err:
            one = err.errors()[0]
            where = ".".join(map(str, one["loc"])) or "answer"
            raise ValueError(f"{self.answer}: {where}: {one['msg']}") from None


@dataclass
class ManualRunner:
    """A runner's place, filled by a person who changes the worktree."""

    ask: Path  # the task, for the person to read

    def run(self, task: str, workspace: Path) -> RunReport:
        """A change is there: a claim the evidence checks. None: a stop."""
        if git(workspace, "status", "--porcelain").strip():
            said = "a person changed the worktree"
            return RunReport("manual", False, "completed_unverified", said, "")
        self.ask.parent.mkdir(parents=True, exist_ok=True)
        self.ask.write_text(task, encoding="utf-8")
        raise Waiting(f"asked: {self.ask}; change the files in {workspace}")
