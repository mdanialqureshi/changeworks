"""scripts/seed_readiness.py: the first READY#<repoId> record."""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from changeworks.stages.intake import readiness_level
from changeworks.state.table import Table

SHA = "c" * 40
NOW = datetime(2026, 11, 25, 10, 0, tzinfo=UTC)
ALL_RUNTIME = {str(n): True for n in range(9, 17)}


def ready_repo(root: Path) -> Path:
    """A clone that passes every file sign (1-8)."""
    (root / "src").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "scripts").mkdir()
    (root / "AGENTS.md").write_text(
        "Code in src/, tests in tests/, check: scripts/check.sh\n"
    )
    (root / "scripts" / "check.sh").write_text("uv run pytest\n")
    (root / "tests" / "test_x.py").write_text("def test_x(): pass\n")
    (root / "uv.lock").write_text("")
    (root / ".gitignore").write_text(".env\n")
    return root


def git(sha: str = SHA, dirty: str = "", code: int = 0) -> Any:
    calls: list[list[str]] = []

    def run(argv: Sequence[str]) -> tuple[int, str]:
        calls.append(list(argv))
        if argv[-2:] == ["rev-parse", "HEAD"]:
            return code, sha + "\n"
        if argv[-2:] == ["status", "--porcelain"]:
            return 0, dirty
        raise AssertionError(argv)

    run.calls = calls  # type: ignore[attr-defined]
    return run


def signs(tmp_path: Path, values: dict[str, bool]) -> Path:
    path = tmp_path / "signs.json"
    path.write_text(json.dumps(values))
    return path


def test_the_record_matches_what_store_writes(seed_readiness, tmp_path):
    repo = ready_repo(tmp_path / "repo")
    table = Table()
    fields = seed_readiness.seed(
        table,
        repo,
        501,
        git(),
        signs={int(k): v for k, v in ALL_RUNTIME.items()},
        now=lambda: NOW,
    )
    assert set(fields) == {
        "level",
        "unlocks",
        "signs",
        "runtime_signs",
        "sha",
        "execution",
        "at",
    }
    # the measured signs 9-16 are kept, so later re-audits can reuse them
    assert fields["runtime_signs"] == ALL_RUNTIME
    assert fields["level"] == 3 and fields["sha"] == SHA
    assert "small-feature" in fields["unlocks"]
    assert fields["execution"] == "seed"
    assert fields["at"] == "2026-11-25T10:00:00Z"
    assert table.get("READY#501", SHA)["level"] == 3
    assert table.get("READY#501", "LATEST")["sha"] == SHA
    # intake now finds it at the head SHA and at any other head
    assert readiness_level(table, 501, SHA) == 3
    assert readiness_level(table, 501, "d" * 40) == 3


def test_file_signs_alone_stay_below_l2(seed_readiness, tmp_path):
    repo = ready_repo(tmp_path / "repo")
    fields = seed_readiness.seed(None, repo, 501, git())
    assert fields["level"] == 1 and fields["unlocks"] == []


def test_a_dirty_tree_or_no_commit_is_refused(seed_readiness, tmp_path):
    repo = ready_repo(tmp_path / "repo")
    with pytest.raises(seed_readiness.ReadinessError, match="uncommitted"):
        seed_readiness.seed(None, repo, 501, git(dirty=" M src/a.py\n"))
    with pytest.raises(seed_readiness.ReadinessError, match="not a git"):
        seed_readiness.seed(None, repo, 501, git(code=128))
    with pytest.raises(seed_readiness.ReadinessError, match="not a git"):
        seed_readiness.seed(None, repo, 501, git(sha="HEAD"))


def test_signs_must_be_9_to_16_and_booleans(seed_readiness, tmp_path):
    repo = ready_repo(tmp_path / "repo")
    with pytest.raises(seed_readiness.ReadinessError, match="9-16"):
        seed_readiness.seed(None, repo, 501, git(), signs={3: True})
    with pytest.raises(seed_readiness.ReadinessError, match="true/false"):
        seed_readiness.read_signs(signs(tmp_path, {"9": "yes"}))
    with pytest.raises(seed_readiness.ReadinessError, match="numbers"):
        seed_readiness.read_signs(signs(tmp_path, {"nine": True}))
    with pytest.raises(seed_readiness.ReadinessError, match="cannot read"):
        seed_readiness.read_signs(tmp_path / "missing.json")
    assert seed_readiness.read_signs(None) == {}


def test_main_writes_and_warns_below_l2(seed_readiness, tmp_path, capsys):
    repo = ready_repo(tmp_path / "repo")
    table = Table()
    argv = ["--repo", str(repo), "--repo-id", "501"]
    assert seed_readiness.main(argv, git(), lambda name: table) == 0
    out = capsys.readouterr().out
    assert "level L1" in out and "R-NOT-READY" in out
    assert table.get("READY#501", "LATEST")["level"] == 1


def test_main_with_signs_reaches_l3(seed_readiness, tmp_path, capsys):
    repo = ready_repo(tmp_path / "repo")
    table = Table()
    argv = [
        "--repo",
        str(repo),
        "--repo-id",
        "501",
        "--signs",
        str(signs(tmp_path, ALL_RUNTIME)),
    ]
    assert seed_readiness.main(argv, git(), lambda name: table) == 0
    out = capsys.readouterr().out
    assert "level L3" in out and "R-NOT-READY" not in out


def test_dry_run_and_refusals(seed_readiness, tmp_path, capsys):
    repo = ready_repo(tmp_path / "repo")

    def no_table(name: str) -> Any:
        raise AssertionError("no table on a dry run")

    argv = ["--repo", str(repo), "--repo-id", "501", "--dry-run"]
    assert seed_readiness.main(argv, git(), no_table) == 0
    assert "would write" in capsys.readouterr().out
    argv = ["--repo", str(repo), "--repo-id", "0", "--dry-run"]
    assert seed_readiness.main(argv, git(), no_table) == 1
    assert "positive" in capsys.readouterr().err
