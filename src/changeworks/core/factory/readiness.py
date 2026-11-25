"""Day 16: is a repository ready for agents? Eight signs, checked by code.

An agent is only as good as the feedback a repository gives it: a map of
where things are, one command that says "healthy or not", tests that run.
Each sign is a file check a person can repeat by hand. A sign that is
there proves a file is there, not that agents will do well.
"""

from dataclasses import dataclass
from pathlib import Path

MAP = "AGENTS.md"
CHECK = "scripts/check.sh"
MAP_LINES = 100  # longer than this and it is a manual, not a map
SIGNS = (  # key, what an agent-ready repository has, what to do if not
    ("map", f"{MAP} exists", f"write {MAP}"),
    ("short", f"{MAP} is short: at most {MAP_LINES} lines", "cut it down"),
    ("places", "it says where the code and the tests are", "name them"),
    ("check", f"{CHECK}: one command checks everything", f"write {CHECK}"),
    ("named", f"{MAP} names that command", f"name {CHECK} in {MAP}"),
    ("tests", "tests exist (tests/test_*.py)", "write a first test"),
    ("lock", "dependencies are locked (uv.lock)", "commit uv.lock"),
    ("secrets", ".env is kept out of git", "add .env to .gitignore"),
)


@dataclass
class Sign:
    """One sign, and whether this repository shows it."""

    name: str
    ok: bool
    fix: str


def text(path: Path) -> str:
    return path.read_text(encoding="utf-8") if path.is_file() else ""


def audit(repo: Path) -> list[Sign]:
    """Look for every sign. Nothing is run and nothing is changed."""
    guide = text(repo / MAP)
    lines = len(guide.splitlines())
    has = {
        "map": bool(guide),
        "short": 0 < lines <= MAP_LINES,
        "places": "src/" in guide and "tests/" in guide,
        "check": (repo / CHECK).is_file(),
        "named": CHECK in guide,
        "tests": any(repo.glob("tests/test_*.py")),
        "lock": (repo / "uv.lock").is_file(),
        "secrets": ".env" in text(repo / ".gitignore").split(),
    }
    return [Sign(name, has[key], fix) for key, name, fix in SIGNS]
