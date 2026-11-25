"""Day 20: verify a change away from the implementer that made it.

What is in the implementer's worktree is its word. Code checks the commit
in a clean checkout, under rules read from the base branch, which the
change cannot edit, and with tests the implementer never saw. What it
finds is an evidence packet about two exact commits.
"""

import shutil
import tomllib
from pathlib import Path

from pydantic import BaseModel, ConfigDict

from changeworks.core.factory.spec import Spec
from changeworks.core.factory.worktree import drop_worktree
from changeworks.core.harness.goal import (
    Check,
    Constraints,
    Goal,
    evaluate_goal,
    missing,
)
from changeworks.core.harness.repo import git

POLICY = ".factory/policy.toml"


class RepoPolicy(BaseModel):
    """`.factory/policy.toml`: what holds for every change to this repo."""

    model_config = ConfigDict(extra="forbid")
    checks: list[Check] = []  # run for every change, before its own
    must_not_touch: list[str] = []
    tests_must_not_shrink: bool = True
    holdout_path: str = "tests/test_holdout.py"  # where hidden tests go
    holdout_command: str = "uv run -q pytest -q tests/test_holdout.py"


def read_policy(repo: Path, base: str) -> RepoPolicy:
    """The policy as the base branch has it, never as a change has it."""
    text = git(repo, "show", f"{base}:{POLICY}")
    return RepoPolicy.model_validate(tomllib.loads(text))


def checkout(repo: Path, path: Path, head: str, base: str) -> None:
    """A clean folder with the files of `head`, compared against `base`."""
    drop_worktree(repo, path)
    where = str(path.resolve())
    git(repo, "worktree", "add", "-q", "--detach", where, head)
    git(path, "reset", "-q", "--soft", base)  # the diff is base to head


def limits(spec: Spec, policy: RepoPolicy) -> Constraints:
    """The spec's limits and the policy's. Neither can loosen the other."""
    own = spec.constraints
    never = own.must_not_touch + policy.must_not_touch
    keep = own.tests_must_not_shrink or policy.tests_must_not_shrink
    both = {"must_not_touch": never, "tests_must_not_shrink": keep}
    return own.model_copy(update=both)


class EvidencePacket(BaseModel):
    """What code found about one change: two commits and every check."""

    model_config = ConfigDict(extra="forbid")
    item: str
    spec_sha256: str
    base_commit: str
    head_commit: str
    checks: list[tuple[str, str]]  # (what was checked, "" or why not)
    review: list[str] | None = None  # objections; None: no review yet

    @property
    def failed(self) -> list[str]:
        return [f"{what}: {why}" for what, why in self.checks if why]

    @property
    def green(self) -> bool:
        """Every check holds and a reviewer had nothing to object to."""
        return not self.failed and self.review == []


def run_checks(
    spec: Spec, policy: RepoPolicy, path: Path, holdout: Path | None
) -> list[tuple[str, str]]:
    """Every check, in the checkout. The holdout comes last, and late."""
    proof = policy.checks + spec.evidence
    goal = Goal(
        id="verify",
        end_state=spec.end_state,
        evidence=proof,
        constraints=limits(spec, policy),
    )
    checks = evaluate_goal(goal, path).checks
    why = "no holdout tests exist for this item"
    if holdout:  # copied in only now: the limits were measured without it
        shutil.copy(holdout, path / policy.holdout_path)
        hidden = Check(name="holdout", command=policy.holdout_command)
        why = missing(hidden, path)
    return [*checks, ("holdout: tests the implementer never saw", why)]


def verify(
    item_id: str,
    spec: Spec,
    sha: str,
    repo: Path,
    path: Path,
    base: str,
    head: str,
    holdout: Path | None,
) -> EvidencePacket:
    """Check the commit `head` against `base`, in a clean checkout."""
    old, new = (git(repo, "rev-parse", x).strip() for x in (base, head))
    if git(repo, "merge-base", old, new).strip() != old:
        late = f"{base} moved after {head} was cut from it"
        raise ValueError(f"{late}: implement the item again")
    policy = read_policy(repo, old)  # the rules of the base, by commit id
    checkout(repo, path, new, old)
    return EvidencePacket(
        item=item_id,
        spec_sha256=sha,
        base_commit=old,
        head_commit=new,
        checks=run_checks(spec, policy, path, holdout),
    )
