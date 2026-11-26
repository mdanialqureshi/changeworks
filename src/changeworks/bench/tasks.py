"""Bench tasks: one directory each, read without opening the answers.

DESIGN §5 "Per task": ``issue.md``, ``meta.toml``, ``holdout/`` (the
factory's, used by Verify), ``scorer/`` (hidden, used only after the
decision) and ``reference.patch``. A tasks directory holds one
sub-directory per task (``<tasks>/<id>/``).

Rules decided here (the design is silent):

- **Only ``issue.md`` and ``meta.toml`` are read** when a task loads.
  ``scorer/`` is only located (its path), and read by
  :mod:`changeworks.bench.score` after the factory has decided;
  ``reference.patch`` and ``wrong.patch`` are never read by the
  factory's code at all.
- **``meta.toml``**: the keys the bench uses are checked (``id``,
  ``title``, ``class``, ``group``, ``base_ref``, ``base_sha``,
  ``expected``, ``code``, ``FAIL_TO_PASS``, ``PASS_TO_PASS``,
  ``[follow_up]``); others (``summary``, ``questions``, ``[injection]``,
  ``[bump]``, ...) are kept for the record and otherwise ignored. The
  directory's name must equal ``id``.
- **``issue.md``**: the first line is ``# <title>``; the body is
  everything after it up to a ``## Comments`` line. Each comment there
  is a ``**<login>** <verb>:`` line followed by its ``> `` quoted lines.
- A **follow-up** (``[follow_up]`` ``reply``) is what the issue's author
  answers when the factory asks; ``code``, when set, is the refusal the
  factory should still give after that reply (``R-AMBIGUOUS``).
"""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

ISSUE = "issue.md"
META = "meta.toml"
COMMENTS = "## Comments"
_COMMENT = re.compile(r"^\*\*(?P<login>[^*\s]+)\*\*\s+\w+:?\s*$")
_SHA = r"^[0-9a-f]{40}$"
_ID = r"^[A-Za-z0-9][A-Za-z0-9_-]{0,39}$"


class TaskError(ValueError):
    """A task directory cannot be used; the message says why."""


class FollowUp(BaseModel):
    model_config = ConfigDict(extra="ignore")

    reply: str = Field(min_length=1)
    code: str = ""


class Meta(BaseModel):
    """The ``meta.toml`` keys the bench reads (others are ignored)."""

    model_config = ConfigDict(extra="allow", populate_by_name=True)

    id: str = Field(pattern=_ID)
    title: str = Field(min_length=1)
    task_class: str = Field(alias="class", min_length=1)
    group: Literal["resolvable", "underspecified", "out-of-scope"]
    base_ref: str = Field(min_length=1)
    base_sha: str = Field(pattern=_SHA)
    expected: Literal["accept", "needs-info", "reject"]
    code: str = ""
    FAIL_TO_PASS: list[str] = Field(default_factory=list)
    PASS_TO_PASS: list[str] = Field(default_factory=list)
    follow_up: FollowUp | None = None


@dataclass(frozen=True)
class Comment:
    login: str
    body: str


@dataclass(frozen=True)
class Task:
    root: Path
    meta: Meta
    title: str
    body: str
    comments: tuple[Comment, ...] = ()

    @property
    def id(self) -> str:
        return self.meta.id

    @property
    def holdout_dir(self) -> Path:
        return self.root / "holdout"

    @property
    def scorer_dir(self) -> Path:
        """Where the hidden scorer is; read only after the decision."""
        return self.root / "scorer"


def parse_issue(text: str) -> tuple[str, str, tuple[Comment, ...]]:
    """``(title, body, comments)`` from an ``issue.md``."""
    lines = text.splitlines()
    if not lines or not lines[0].startswith("# "):
        raise TaskError("issue.md must start with '# <title>'")
    title = lines[0][2:].strip()
    if not title:
        raise TaskError("issue.md has an empty title")
    rest = lines[1:]
    cut = next(
        (i for i, line in enumerate(rest) if line.strip() == COMMENTS),
        len(rest),
    )
    body = "\n".join(rest[:cut]).strip("\n") + "\n"
    return title, body, _comments(rest[cut + 1 :])


def _comments(lines: list[str]) -> tuple[Comment, ...]:
    found: list[Comment] = []
    login: str | None = None
    quoted: list[str] = []

    def close() -> None:
        if login is not None:
            text = "\n".join(quoted).strip("\n")
            if text:
                found.append(Comment(login, text + "\n"))

    for line in lines:
        head = _COMMENT.match(line.strip())
        if head:
            close()
            login, quoted = head["login"], []
        elif login is not None and line.startswith(">"):
            quoted.append(line[2:] if line.startswith("> ") else line[1:])
    close()
    return tuple(found)


def load(root: Path) -> Task:
    """One task directory."""
    issue, meta = root / ISSUE, root / META
    if not issue.is_file() or not meta.is_file():
        raise TaskError(f"{root.name}: needs {ISSUE} and {META}")
    try:
        raw: dict[str, Any] = tomllib.loads(meta.read_text("utf-8"))
        parsed = Meta.model_validate(raw)
    except (tomllib.TOMLDecodeError, ValidationError) as exc:
        detail = str(exc).splitlines()[0]
        raise TaskError(
            f"{root.name}: {META} is not valid ({detail})"
        ) from None
    if parsed.id != root.name:
        raise TaskError(f"{root.name}: id is {parsed.id!r}")
    title, body, comments = parse_issue(issue.read_text("utf-8"))
    return Task(root, parsed, title, body, comments)


def load_all(tasks: Path, only: list[str] | None = None) -> list[Task]:
    """Every task under ``tasks`` (by id), or just ``only``'s, in order."""
    if not tasks.is_dir():
        raise TaskError(f"{tasks} is not a directory")
    dirs = sorted(p for p in tasks.iterdir() if (p / META).is_file())
    if only:
        names = {p.name for p in dirs}
        unknown = sorted(set(only) - names)
        if unknown:
            raise TaskError(f"no such task: {', '.join(unknown)}")
        dirs = [p for p in dirs if p.name in set(only)]
    if not dirs:
        raise TaskError(f"no tasks under {tasks}")
    return [load(p) for p in dirs]
