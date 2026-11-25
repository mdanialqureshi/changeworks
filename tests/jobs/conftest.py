"""Fixtures for the workflow job tests: temporary git repos, no network."""

from collections.abc import Callable
from pathlib import Path

import pytest
from jobhelpers import BASE_FILES, run_git, write


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A committed repo shaped like a ready target."""
    root = tmp_path / "repo"
    root.mkdir()
    run_git(root, "init", "-q", "-b", "main")
    write(root, BASE_FILES)
    run_git(root, "add", "-A")
    run_git(root, "commit", "-q", "-m", "base")
    return root


@pytest.fixture
def make_patch(repo: Path) -> Callable[[dict[str, str | None]], str]:
    """Build a patch against HEAD from edits ({path: text or None}),
    then put the work tree back."""

    def build(edits: dict[str, str | None]) -> str:
        for rel, text in edits.items():
            path = repo / rel
            if text is None:
                path.unlink()
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text)
        run_git(repo, "add", "-A")
        patch = run_git(repo, "diff", "--cached", "--binary", "HEAD")
        run_git(repo, "reset", "-q", "--hard", "HEAD")
        run_git(repo, "clean", "-fdq")
        return patch

    return build
