"""Shared helpers for the workflow job tests (temporary git repos)."""

import subprocess
from pathlib import Path

from changeworks.untrusted import spec_hash

GIT_ID = ("-c", "user.name=Test", "-c", "user.email=test@example.com")
SPEC = "End state: total([]) returns 0.\nEvidence: a repro test.\n"
ITEM = "W-123-45-1"
NONCE = "nonce-0123456789abcdef"

AGENTS = """\
# Map
Code lives in src/, tests in tests/.
Run scripts/check.sh before you finish.
"""

TOTALS = "def total(xs):\n    return sum(xs) if xs else None\n"
TEST_TOTALS = (
    "from pkg.totals import total\n\n\n"
    "def test_sum():\n    assert total([1, 2]) == 3\n"
)

BASE_FILES = {
    "AGENTS.md": AGENTS,
    "scripts/check.sh": "uv run pytest -q\n",
    "src/pkg/__init__.py": "",
    "src/pkg/totals.py": TOTALS,
    "tests/test_totals.py": TEST_TOTALS,
    "uv.lock": "version = 1\n",
    ".gitignore": ".env\n.venv/\n",
    "pyproject.toml": "[project]\nname = 'pkg'\n",
}


def run_git(repo: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", *GIT_ID, "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout


def write(repo: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)


def head(repo: Path) -> str:
    return run_git(repo, "rev-parse", "HEAD").strip()


def spec_fields(spec: str = SPEC) -> dict[str, str]:
    return {"spec": spec, "spec_sha256": spec_hash(spec)}
