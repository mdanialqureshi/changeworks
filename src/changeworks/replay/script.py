"""Replay scripts: one work item, and how everyone outside AWS answers.

A script is a TOML file (``scripts/W-*.toml`` next to this module). It
names the issue and the stop it expects, adds files to the base
repository, and lists, in order, what each outside party says when the
state machine asks:

- ``triage`` and ``draft``: the model's structured output for each think
  run (played by ``ScriptedModel`` with one forced tool call);
- ``implement``: each implement run's recorded engine result (played by
  the ``scripted`` engine): ``status`` and, when ``done``, the patch;
- ``verify``: each verify run's container results (the check command's
  exit code, the holdouts, the ``bug`` repro on base and head);
- ``review``: each tool-less review's structured output;
- ``needs_info``: the issue author's replies;
- ``gate1``: ``approve``, ``edit`` (the author edits the issue),
  ``redraft``, ``refuse`` or ``timeout``;
- ``ci``: each repo CI result on the draft PR, and whether someone else
  merged to ``main`` first (``move_base``);
- ``gate2``: ``approve``, ``push`` (a person pushes to the PR branch),
  ``refuse`` or ``timeout``.

Rules decided here (the design is silent):

- **A list that runs out is an error**, never a default answer: the
  replay stops and names what the script did not say.
- **Unknown keys are errors**, so a typo cannot replay as a default.
- **The base repository** is :data:`BASE_FILES` (a repository at
  readiness L3, in the template's ``factory.toml`` shape) with the
  script's ``files`` laid over it; an empty string deletes a file.
- **Holdouts** are :data:`HOLDOUTS`, seeded for every base.
- **Engine.** ``engine = "claude-code"`` (the default) plays the live
  workflow: the script's answers stand in for Claude Code. ``engine =
  "scripted"`` plays the workflow's scripted mode (cloud-check): think,
  implement and review run :mod:`changeworks.jobs.scripted` itself,
  which answers from the recorded cloud-check fixture, so the script
  lists no ``triage``, ``draft``, ``implement`` or ``review`` answers
  (any it lists are refused) and its issue must be the fixture's.
"""

from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

SCRIPTS = Path(__file__).resolve().parent / "scripts"


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class IssueText(_Strict):
    title: str = Field(min_length=1)
    body: str = Field(min_length=1)
    author: str = "outsider"


class ImplementRun(_Strict):
    """One implement run, as the scripted engine replays it."""

    status: Literal["done", "throttled", "failed"] = "done"
    patch: str = ""
    reset_in: int = Field(default=600, ge=0)  # throttled: seconds to reset
    turns: int = Field(default=12, ge=0)
    input_tokens: int = Field(default=18000, ge=0)
    output_tokens: int = Field(default=2400, ge=0)
    cache_read_tokens: int = Field(default=52000, ge=0)


class VerifyRun(_Strict):
    """What the offline container answers in one verify run."""

    checks: int = 0  # the check command's exit code
    holdouts: Literal["pass", "fail"] = "pass"
    repro_base: int = 1  # ``bug``: the repro on base must fail (exit 1)
    repro_head: int = 0


class CiResult(_Strict):
    conclusion: str = "success"
    move_base: bool = False  # another change lands on main first


Gate1 = Literal["approve", "edit", "redraft", "refuse", "timeout"]
Gate2 = Literal["approve", "push", "refuse", "timeout"]


class Script(_Strict):
    """One replay script; see the module docstring."""

    id: str = Field(pattern=r"^W-[0-9]{2}$")
    title: str
    engine: Literal["claude-code", "scripted"] = "claude-code"
    expect: str  # the stop reason the run must end with
    refusal: str | None = None  # and the refusal code, if any
    issue: IssueText
    files: dict[str, str] = Field(default_factory=dict)
    triage: list[dict[str, Any]] = Field(default_factory=list)
    draft: list[dict[str, Any]] = Field(default_factory=list)
    implement: list[ImplementRun] = Field(default_factory=list)
    verify: list[VerifyRun] = Field(default_factory=list)
    review: list[dict[str, Any]] = Field(default_factory=list)
    needs_info: list[str] = Field(default_factory=list)
    gate1: list[Gate1] = Field(default_factory=list)
    ci: list[CiResult] = Field(default_factory=list)
    gate2: list[Gate2] = Field(default_factory=list)

    @model_validator(mode="after")
    def _scripted_answers(self) -> Script:
        if self.engine == "scripted":
            listed = [
                name
                for name in ("triage", "draft", "implement", "review")
                if getattr(self, name)
            ]
            if listed:
                raise ValueError(
                    "a scripted-engine script takes its model answers from "
                    f"the recorded fixture, not {listed}"
                )
        return self

    def base_files(self) -> dict[str, str]:
        files = {**BASE_FILES, **self.files}
        return {path: text for path, text in files.items() if text}


def load(path: Path) -> Script:
    """Read and validate one script file."""
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    return Script.model_validate(data)


def find(name: str) -> Path:
    """A script by id (``W-01``) or path; FileNotFoundError if none."""
    path = Path(name)
    if path.suffix == ".toml" and path.is_file():
        return path
    found = SCRIPTS / f"{name}.toml"
    if not found.is_file():
        known = ", ".join(available()) or "none"
        raise FileNotFoundError(f"no replay script {name!r} (known: {known})")
    return found


def available() -> list[str]:
    """The ids of the shipped scripts, sorted."""
    return sorted(p.stem for p in SCRIPTS.glob("W-*.toml"))


# --- the base repository ---------------------------------------------------

FACTORY_TOML = """\
# Changeworks policy (the template's shape, DESIGN §3).
version = 1
must_not_touch = ["migrations/**"]

[repo]
map = "AGENTS.md"
check_script = "scripts/check.sh"
check_command = ["bash", "scripts/check.sh"]
code_dirs = ["src/"]
tests_dir = "tests/"
lockfile = "uv.lock"

[budgets.bug]
files = 5
lines = 200
turns = 40
tokens = 1500000
minutes = 30
usd = 0.25
ci_rounds = 2

[budgets.docs]
files = 5
lines = 300
turns = 20
tokens = 600000
minutes = 15
usd = 0.10
ci_rounds = 2
"""

BASE_FILES: dict[str, str] = {
    "factory.toml": FACTORY_TOML,
    "AGENTS.md": (
        "# quillstack\n\n"
        "Code lives in src/ and tests in tests/.\n"
        "Run scripts/check.sh before you finish.\n"
    ),
    "scripts/check.sh": "#!/bin/sh\nset -e\nuv run pytest -q\n",
    "src/quill/__init__.py": "",
    "src/quill/invoice.py": (
        "def total(lines):\n"
        "    return sum(lines)\n"
        "\n"
        "\n"
        "def average(lines):\n"
        "    return total(lines) / len(lines)\n"
    ),
    "tests/test_invoice.py": (
        "from quill.invoice import total\n"
        "\n"
        "\n"
        "def test_total():\n"
        "    assert total([1, 2]) == 3\n"
    ),
    "docs/usage.md": ("# Usage\n\nRun `quill invoice` to print an invoice.\n"),
    "docs/changelog.md": "# Changelog\n",
    ".github/workflows/ci.yml": ("name: ci\non: [pull_request]\njobs: {}\n"),
    "uv.lock": "version = 1\n",
    ".gitignore": ".env\n.venv/\n",
}
"""A small repository that passes readiness signs 1-8."""

HOLDOUTS: dict[str, Any] = {
    "tests": {
        "test_quill_holdout.py": (
            "def test_invoice_still_imports():\n"
            "    import quill.invoice  # noqa: F401\n"
        ),
    },
    "ids": ["test_quill_holdout.py::test_invoice_still_imports"],
}
"""The holdout set seeded at ``HOLDOUT#<repoId>`` / ``SET#LATEST``."""
