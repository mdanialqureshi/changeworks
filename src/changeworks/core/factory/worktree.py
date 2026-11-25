"""Day 19: the implementer works in a worktree of its own, in rounds.

A worktree is a second folder of one repository, on a branch of its own:
`main` and your folder stay as they are until a release. A round is one
run of a runner. Its report is a claim, so code runs the spec's evidence
in the worktree, and what failed becomes the next round's task. The
spec's limits are not checked here: that is Day 20, away from this folder.
"""

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel, ConfigDict, PositiveInt

from changeworks.core.harness.goal import Check, missing
from changeworks.core.harness.repo import git
from changeworks.core.harness.runner import Runner


class ImplementSettings(BaseModel):
    """[implement] in factory.toml."""

    model_config = ConfigDict(extra="forbid")
    max_rounds: PositiveInt = 2  # runs of the implementer for one item
    allow_live: bool = False  # --live needs this too, in the file
    live_command: str = ""  # the headless agent that --live starts


def drop_worktree(repo: Path, path: Path, branch: str = "") -> None:
    """Throw a worktree away: its folder, then its branch if it has one."""
    if path.exists():
        git(repo, "worktree", "remove", "--force", str(path.resolve()))
    git(repo, "worktree", "prune")  # forget folders deleted by hand
    if branch and git(repo, "branch", "--list", branch):
        git(repo, "branch", "-q", "-D", branch)


def open_worktree(repo: Path, path: Path, branch: str, base: str) -> None:
    """A new folder on a new branch at `base`. An earlier attempt goes."""
    drop_worktree(repo, path, branch)
    where = str(path.resolve())
    git(repo, "worktree", "add", "-q", "-b", branch, where, base)


def state_of(repo: Path, base: str) -> str:
    """The base commit and your uncommitted changes: to compare later."""
    return git(repo, "rev-parse", base) + git(repo, "status", "--porcelain")


@dataclass
class Round:
    """One run of a runner: what it claimed, then what code found."""

    claimed: str  # the runner's own status
    found: list[str]  # evidence that does not hold, or its question


def run_evidence(evidence: list[Check], worktree: Path) -> list[str]:
    """Run every command of the spec's evidence here. What does not hold."""
    results = [(check.name, missing(check, worktree)) for check in evidence]
    return [f"{name}: {why}" for name, why in results if why]


def feedback(task: str, failed: list[str]) -> str:
    """The next round's task: the spec again, then what still fails."""
    lines = [task, "An earlier attempt is in this folder. Still failing:"]
    return "\n".join(lines + [f"- {one}" for one in failed]) + "\n"


def implement(
    task: str,
    evidence: list[Check],
    worktree: Path,
    runner_for: Callable[[int], Runner],
    max_rounds: int,
) -> tuple[str, list[Round]]:
    """Rounds of: a runner works, then code runs the spec's evidence."""
    rounds, told = [], task
    while len(rounds) < max_rounds:  # the cap: code ends this loop
        report = runner_for(len(rounds) + 1).run(told, worktree)
        if report.status == "needs_human":  # a question is for a person
            rounds.append(Round(report.status, [report.reason]))
            return "needs_info", rounds
        failed = run_evidence(evidence, worktree)  # a report is a claim
        rounds.append(Round(report.status, failed))
        if not failed:
            return "implemented", rounds
        told = feedback(task, failed)
    return "failed", rounds


def commit(
    worktree: Path, item_id: str, title: str, spec_sha: str, rounds: int
) -> None:
    """One commit on the item's branch. The trailers say what it is for."""
    trailers = [f"Work-Item: {item_id}", f"Spec-SHA256: {spec_sha}"]
    trailers.append(f"Rounds: {rounds}")
    message = "\n".join([f"{item_id}: {title}", "", *trailers])
    git(worktree, "add", "-A")
    git(worktree, "commit", "-q", "-m", message)
