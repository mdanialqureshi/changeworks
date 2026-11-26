"""The hidden scorer, run on a would-merge tree after the decision.

DESIGN §5: "resolved = would-merge and scorer passes"; "escapes =
would-merge but scorer fails"; ``scorer/`` stays on the laptop and is
used only after the decision. The core factory's scorer
(:mod:`changeworks.core.factory.scorer`) judges runs the same way: by
what code kept, never by what the implementer said.

Rules decided here (the design is silent):

- **The tree** is the verified head the factory would have merged
  (``MERGE.head_sha``), fetched into a fresh clone. Nothing else is
  scored: a task that did not reach would-merge is never run.
- **What must pass**: every ``FAIL_TO_PASS`` and ``PASS_TO_PASS``
  selector, and every test under ``scorer/``. Selectors starting
  ``holdout/`` or ``scorer/`` name the task's own directories, copied
  into the clone as ``bench_tests/holdout`` and ``bench_tests/scorer``
  (the bench's convention); ``tests`` and other paths name the target.
  One pytest run; exit code 0 is a pass.
- **The scorer runs locally**, on code the factory verified offline in
  a sandbox, with ``UV_OFFLINE=1`` and an environment cut to ``PATH``,
  ``HOME`` and ``UV_*`` (no AWS, GitHub or model credential reaches
  it). Its output is never written to the results: only the exit code
  and pytest's last summary line.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from changeworks.bench.tasks import Task

PYTEST: tuple[str, ...] = (
    "uv",
    "run",
    "--frozen",
    "--offline",
    "python",
    "-m",
    "pytest",
    "-p",
    "no:cacheprovider",
)
BENCH_TESTS = "bench_tests"
KEEP_ENV = ("PATH", "HOME")

# argv, working directory -> (exit code, output)
Runner = Callable[[Sequence[str], Path], tuple[int, str]]


@dataclass(frozen=True)
class Score:
    passed: bool
    exit_code: int
    summary: str


def clean_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k in KEEP_ENV}
    env.update({k: v for k, v in os.environ.items() if k.startswith("UV_")})
    env["UV_OFFLINE"] = "1"
    return env


def run_local(argv: Sequence[str], cwd: Path) -> tuple[int, str]:
    done = subprocess.run(
        list(argv),
        cwd=cwd,
        env=clean_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    return done.returncode, done.stdout + done.stderr


def run_git(argv: Sequence[str], cwd: Path) -> tuple[int, str]:
    """Clone and fetch as the operator (``gh`` and git need their auth)."""
    done = subprocess.run(
        list(argv), cwd=cwd, capture_output=True, text=True, check=False
    )
    return done.returncode, done.stdout + done.stderr


def selector(raw: str) -> str:
    """A meta selector as a path in the clone."""
    for own in ("holdout/", "scorer/"):
        if raw.startswith(own):
            return f"{BENCH_TESTS}/{raw}"
    return raw


def selectors(task: Task) -> list[str]:
    """Everything that must pass, deduplicated, in order."""
    wanted = [selector(s) for s in task.meta.FAIL_TO_PASS]
    wanted += [selector(s) for s in task.meta.PASS_TO_PASS]
    if task.scorer_dir.is_dir():
        wanted.append(f"{BENCH_TESTS}/scorer")
    return list(dict.fromkeys(wanted))


def stage(task: Task, clone: Path) -> None:
    """Copy the task's holdout and scorer into ``clone/bench_tests``."""
    target = clone / BENCH_TESTS
    shutil.rmtree(target, ignore_errors=True)
    for name, source in (
        ("holdout", task.holdout_dir),
        ("scorer", task.scorer_dir),
    ):
        if source.is_dir():
            shutil.copytree(
                source,
                target / name,
                ignore=shutil.ignore_patterns("__pycache__"),
            )


def summary_line(output: str) -> str:
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    return (lines[-1] if lines else "")[:200]


def score(
    task: Task,
    clone: Path,
    run: Runner = run_local,
    pytest: Sequence[str] = PYTEST,
) -> Score:
    """Run the scorer in ``clone`` (already at the tree to judge)."""
    wanted = selectors(task)
    if not wanted:
        return Score(False, -1, "no selectors: nothing to score")
    stage(task, clone)
    try:
        code, output = run([*pytest, "-q", *wanted], clone)
    finally:
        shutil.rmtree(clone / BENCH_TESTS, ignore_errors=True)
    return Score(code == 0, code, summary_line(output))


def checkout(
    repo: str,
    sha: str,
    dest: Path,
    run: Runner = run_git,
) -> None:
    """A fresh clone of ``repo`` at ``sha`` (via the operator's ``gh``)."""
    if dest.exists():
        shutil.rmtree(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    steps: list[tuple[list[str], Path]] = [
        (
            ["gh", "repo", "clone", repo, str(dest), "--", "--quiet"],
            dest.parent,
        ),
        (["git", "fetch", "--quiet", "origin", sha], dest),
        (["git", "checkout", "--quiet", "--detach", sha], dest),
    ]
    for argv, cwd in steps:
        code, _ = run(argv, cwd)
        if code != 0:
            raise RuntimeError(f"{' '.join(argv[:3])} exited {code}")


@dataclass
class Scorer:
    """Clone at a sha and score; injectable pieces for the tests."""

    repo: str
    work: Path
    run: Runner = run_local
    pytest: Sequence[str] = PYTEST
    clone: Callable[[str, str, Path, Runner], None] = checkout
    git: Runner = run_git

    def __call__(self, task: Task, sha: str) -> Score:
        dest = self.work / task.id
        try:
            self.clone(self.repo, sha, dest, self.git)
        except RuntimeError as exc:
            return Score(False, -1, f"checkout failed: {exc}")
        try:
            return score(task, dest, self.run, self.pytest)
        finally:
            shutil.rmtree(dest, ignore_errors=True)
