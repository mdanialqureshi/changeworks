"""Holdout sets: read, check and key a directory of holdout tests.

The pure half of ``scripts/seed_holdouts.py`` (whose docstring states
the rules), shared with ``changeworks bench``, which seeds each frozen
task's holdouts before it files the task. Nothing here touches AWS.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any

from changeworks.stages import iso

MAX_TEXT_BYTES = 350_000
_SHA_RE = re.compile(r"[0-9a-f]{40}")


class HoldoutError(ValueError):
    """The set cannot be seeded; the message says why."""


@dataclass(frozen=True)
class HoldoutSet:
    """The tests (path to text) and the IDs that must pass."""

    tests: dict[str, str]
    ids: tuple[str, ...]

    @property
    def size(self) -> int:
        return sum(len(t.encode("utf-8")) for t in self.tests.values())


def safe_path(rel: str) -> str:
    """``rel`` if it is a safe relative ``*.py`` path, else HoldoutError."""
    parts = rel.split("/")
    if (
        not rel.endswith(".py")
        or rel.startswith("/")
        or "\\" in rel
        or any(p in ("", ".", "..") for p in parts)
    ):
        raise HoldoutError(f"unsafe holdout path {rel!r}")
    return rel


def read_tests(root: Path) -> dict[str, str]:
    """Every ``*.py`` under ``root``, by POSIX path relative to it."""
    if not root.is_dir():
        raise HoldoutError(f"{root} is not a directory")
    tests: dict[str, str] = {}
    for path in sorted(root.rglob("*.py")):
        rel = path.relative_to(root).as_posix()
        if "__pycache__" in rel.split("/") or not path.is_file():
            continue
        try:
            tests[safe_path(rel)] = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            raise HoldoutError(f"{rel} is not UTF-8") from None
    return tests


def is_test_file(rel: str) -> bool:
    name = PurePosixPath(rel).name
    return name.startswith("test_") or name.endswith("_test.py")


def collect_ids(rel: str, source: str) -> list[str]:
    """pytest IDs in one file, from its syntax tree (nothing runs)."""
    try:
        tree = ast.parse(source, filename=rel)
    except SyntaxError:
        raise HoldoutError(f"{rel} does not parse") from None
    found: list[str] = []
    test_def = (ast.FunctionDef, ast.AsyncFunctionDef)
    for node in tree.body:
        if isinstance(node, test_def) and node.name.startswith("test"):
            found.append(f"{rel}::{node.name}")
        elif isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
            for inner in node.body:
                if isinstance(inner, test_def) and inner.name.startswith(
                    "test"
                ):
                    found.append(f"{rel}::{node.name}::{inner.name}")
    return found


def build_set(root: Path, ids: Sequence[str] | None = None) -> HoldoutSet:
    """Read and check a holdout directory."""
    tests = read_tests(root)
    if not tests:
        raise HoldoutError(f"no *.py files under {root}")
    if ids is None:
        chosen = [
            test_id
            for rel, text in tests.items()
            if is_test_file(rel)
            for test_id in collect_ids(rel, text)
        ]
    else:
        chosen = [i.strip() for i in ids if i.strip()]
        unknown = [i for i in chosen if i.split("::")[0] not in tests]
        if unknown:
            raise HoldoutError(f"IDs name no file of the set: {unknown}")
    if not chosen:
        raise HoldoutError("no test IDs: verify needs at least one")
    held = HoldoutSet(tests=tests, ids=tuple(dict.fromkeys(chosen)))
    if held.size > MAX_TEXT_BYTES:
        raise HoldoutError(
            f"the set is {held.size} bytes; the limit is {MAX_TEXT_BYTES}"
        )
    return held


def items(
    held: HoldoutSet, repo_id: int, sha: str, now: datetime
) -> list[dict[str, Any]]:
    """The ``SET#<sha>`` and ``SET#LATEST`` items."""
    if repo_id < 1:
        raise HoldoutError("the repo ID is a positive number")
    if not _SHA_RE.fullmatch(sha):
        raise HoldoutError("the base SHA is 40 lowercase hex characters")
    fields = {
        "tests": dict(held.tests),
        "ids": list(held.ids),
        "base_sha": sha,
        "count": len(held.ids),
        "seeded_at": iso(now),
    }
    pk = f"HOLDOUT#{repo_id}"
    return [
        {"pk": pk, "sk": f"SET#{sha}", **fields},
        {"pk": pk, "sk": "SET#LATEST", **fields},
    ]
