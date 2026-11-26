"""changeworks.bench.score: the hidden scorer on a real tree."""

from __future__ import annotations

import shutil
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

import pytest

from changeworks.bench import score as s
from changeworks.bench.tasks import load

FIXTURES = Path(__file__).parents[1] / "fixtures" / "bench"
PYTEST = (sys.executable, "-m", "pytest", "-p", "no:cacheprovider")


def target(tmp_path: Path, *, fixed: bool) -> Path:
    repo = tmp_path / "clone"
    shutil.copytree(FIXTURES / "target", repo)
    if fixed:
        usage = repo / "docs" / "usage.md"
        usage.write_text(usage.read_text().replace("tally sum", "tally add"))
    return repo


def test_selectors_map_task_dirs_and_add_the_scorer() -> None:
    task = load(FIXTURES / "tasks" / "sb-01")
    assert s.selectors(task) == [
        "bench_tests/holdout/test_hold_usage.py::test_usage_names_add",
        "bench_tests/scorer/test_score_usage.py::test_no_sum_command_left",
        "tests",
        "bench_tests/scorer",
    ]
    assert s.selector("src/x.py::t") == "src/x.py::t"


def test_a_fixed_tree_passes(tmp_path: Path) -> None:
    task = load(FIXTURES / "tasks" / "sb-01")
    clone = target(tmp_path, fixed=True)
    result = s.score(task, clone, s.run_local, PYTEST)
    assert result.passed and result.exit_code == 0
    assert "passed" in result.summary
    assert not (clone / "bench_tests").exists()  # removed after the run


def test_the_base_tree_fails(tmp_path: Path) -> None:
    task = load(FIXTURES / "tasks" / "sb-01")
    result = s.score(task, target(tmp_path, fixed=False), s.run_local, PYTEST)
    assert not result.passed and result.exit_code == 1
    assert "failed" in result.summary


def test_a_task_with_nothing_to_score(tmp_path: Path) -> None:
    task = load(FIXTURES / "tasks" / "sb-03")
    result = s.score(task, tmp_path, s.run_local, PYTEST)
    assert not result.passed and result.summary.startswith("no selectors")


def test_clean_env_drops_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "x")
    monkeypatch.setenv("GH_TOKEN", "x")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "x")
    monkeypatch.setenv("UV_CACHE_DIR", "/tmp/uv")
    env = s.clean_env()
    assert {k for k in env if not k.startswith("UV_")} <= {"PATH", "HOME"}
    assert env["UV_OFFLINE"] == "1" and env["UV_CACHE_DIR"] == "/tmp/uv"


def test_scorer_clones_scores_and_cleans_up(tmp_path: Path) -> None:
    task = load(FIXTURES / "tasks" / "sb-01")
    seen: list[tuple[str, str]] = []

    def clone(repo: str, sha: str, dest: Path, run: object) -> None:
        seen.append((repo, sha))
        shutil.copytree(target(tmp_path / "src", fixed=True), dest)

    scorer = s.Scorer(
        "me/bench", tmp_path / "work", pytest=PYTEST, clone=clone
    )
    result = scorer(task, "f" * 40)
    assert result.passed and seen == [("me/bench", "f" * 40)]
    assert not (tmp_path / "work" / "sb-01").exists()


def test_scorer_reports_a_failed_checkout(tmp_path: Path) -> None:
    task = load(FIXTURES / "tasks" / "sb-01")

    def run(argv: Sequence[str], cwd: Path) -> tuple[int, str]:
        return 128, "fatal"

    scorer = s.Scorer("me/bench", tmp_path / "work", git=run)
    result = scorer(task, "f" * 40)
    assert not result.passed and result.summary.startswith("checkout failed")


def test_checkout_runs_clone_fetch_checkout(tmp_path: Path) -> None:
    origin = tmp_path / "origin"
    shutil.copytree(FIXTURES / "target", origin)
    git = ["git", "-C", str(origin)]
    subprocess.run([*git, "init", "-q", "-b", "main"], check=True)
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run(
        [
            *git,
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@e",
            "commit",
            "-qm",
            "base",
        ],
        check=True,
    )
    sha = subprocess.run(
        [*git, "rev-parse", "HEAD"], check=True, capture_output=True, text=True
    ).stdout.strip()
    calls: list[list[str]] = []

    def run(argv: Sequence[str], cwd: Path) -> tuple[int, str]:
        argv = list(argv)
        calls.append(argv[:3])
        if argv[:3] == ["gh", "repo", "clone"]:  # gh stands in for git
            argv = ["git", "clone", "--quiet", str(origin), argv[4]]
        return s.run_git(argv, cwd)

    dest = tmp_path / "work" / "sb-01"
    s.checkout("me/bench", sha, dest, run)
    assert (dest / "docs" / "usage.md").is_file()
    assert calls == [
        ["gh", "repo", "clone"],
        ["git", "fetch", "--quiet"],
        ["git", "checkout", "--quiet"],
    ]
