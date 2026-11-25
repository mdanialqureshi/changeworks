"""The task contract: classes, risk, refusals, diff policy and readiness.

Everything here is deterministic and model-free. It implements DESIGN.md
§3 (the task contract table, refusal codes, run stops and the readiness
audit), §2.2 step 7 (verify's diff policy and denylist), §2.3 (which
paths are auto-merge-eligible) and §2.4 ("Protected paths").

Path rules, shared by every function below (the design is silent on
them, so the simplest safe rule is used):

* Paths are repository-relative POSIX paths as git prints them. A
  leading ``./`` is dropped. An empty path, an absolute path, a
  backslash, or an empty, ``.`` or ``..`` segment makes the path
  *unsafe*; unsafe paths are treated as protected (fail closed).
* Globs are matched case-insensitively, because the default macOS and
  Windows filesystems are, so ``claude.md`` is protected like
  ``CLAUDE.md``.
* ``**/`` means "at any depth, including the root".
"""

from collections.abc import Callable, Iterable, Mapping
from enum import IntEnum, StrEnum
from pathlib import PurePosixPath
from typing import Self

from pydantic import BaseModel, ConfigDict, Field, model_validator


class TaskClass(StrEnum):
    """The six task classes of §3.

    The design writes ``lint``/``types``; its value here is
    ``lint-types`` because the value is used in labels (``type:*``) and
    in issue-form file names (``factory-<class>.yml``, §3), where a
    slash would make a directory.
    """

    BUG = "bug"
    TEST = "test"
    DOCS = "docs"
    LINT_TYPES = "lint-types"
    DEPS_FIX = "deps-fix"
    SMALL_FEATURE = "small-feature"


class Risk(StrEnum):
    """Risk tiers (§2.3, §3). High is refused ``R-HIGH-RISK`` in v1."""

    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


CLASS_RISK: dict[TaskClass, Risk] = {
    TaskClass.BUG: Risk.MEDIUM,
    TaskClass.TEST: Risk.LOW,
    TaskClass.DOCS: Risk.LOW,
    TaskClass.LINT_TYPES: Risk.LOW,
    TaskClass.DEPS_FIX: Risk.MEDIUM,
    TaskClass.SMALL_FEATURE: Risk.MEDIUM,
}
"""Each class's risk before paths are looked at (§3 table, §2.3)."""


class Refusal(StrEnum):
    """The eleven refusal codes of §3."""

    R_SECURITY = "R-SECURITY"
    R_INFRA = "R-INFRA"
    R_DATA = "R-DATA"
    R_PERF = "R-PERF"
    R_AMBIGUOUS = "R-AMBIGUOUS"
    R_EXTERNAL = "R-EXTERNAL"
    R_LARGE = "R-LARGE"
    R_UI_UNVERIFIABLE = "R-UI-UNVERIFIABLE"
    R_NOT_READY = "R-NOT-READY"
    R_UNTRUSTED = "R-UNTRUSTED"
    R_HIGH_RISK = "R-HIGH-RISK"


class RunStop(StrEnum):
    """The seven run stops of §3.

    ``THROTTLED`` waits for the reset and reruns from base; it is never
    a failure (§2.2 step 6).
    """

    BUDGET_EXCEEDED = "budget_exceeded"
    MONTHLY_BUDGET = "monthly_budget"
    CI_ROUNDS = "ci_rounds"
    REVIEW_BLOCK = "review_block"
    APPROVAL_TIMEOUT = "approval_timeout"
    THROTTLED = "throttled"
    PAUSED = "paused"


# --- paths -----------------------------------------------------------------

LOCKFILES: tuple[str, ...] = (
    "**/*.lock",  # uv.lock, poetry.lock, Pipfile.lock, pdm.lock, ...
    "**/package-lock.json",
    "**/npm-shrinkwrap.json",
    "**/pnpm-lock.yaml",
    "**/bun.lockb",
    "**/go.sum",
)
"""Lockfiles, which are both protected (§2.4) and denylisted (§2.2)."""

PROTECTED_PATHS: tuple[str, ...] = (
    "**/.github",
    "**/.github/**",
    "**/.claude",
    "**/.claude/**",
    "**/.mcp.json",
    "**/CLAUDE.md",
    "**/CLAUDE.local.md",
    "**/CODEOWNERS",
    "**/factory.toml",
    *LOCKFILES,
    "infra/**",
    "cdk.json",
)
"""§2.4 "Protected paths": any match raises a task to high risk.

Decisions where §2.4 is silent:

* ``.github``, ``.claude``, ``.mcp.json``, ``CLAUDE.md`` and
  ``factory.toml`` are protected at any depth: Claude Code reads nested
  ``CLAUDE.md`` files and ``.claude/`` directories, and refusing a rare
  legitimate nested file costs less than missing one.
* ``CLAUDE.local.md`` is protected with ``CLAUDE.md``: Claude Code
  loads it the same way.
* ``CODEOWNERS`` is protected wherever it lives (GitHub reads it from
  ``.github/``, the root or ``docs/``); §2.3's enforcement rests on it,
  and ``docs/CODEOWNERS`` would otherwise look like a docs path.
* "infra" is the root ``infra/`` directory (§2.8) and ``cdk.json``.
"""

CI_FILES: tuple[str, ...] = (
    "**/.github/workflows/**",
    "**/.gitlab-ci.yml",
    "**/.circleci/**",
    "**/.travis.yml",
    "**/.buildkite/**",
    "**/azure-pipelines.yml",
    "**/bitbucket-pipelines.yml",
    "**/Jenkinsfile",
    "**/.pre-commit-config.yaml",
)
""""CI files" in §2.2 step 7, for the CI systems a target might use."""

DIFF_DENYLIST: tuple[str, ...] = (
    "**/conftest.py",
    *CI_FILES,
    *LOCKFILES,
    "**/pytest.ini",
    "**/tox.ini",
    "**/setup.cfg",
    "**/pyproject.toml",
    "**/noxfile.py",
    "**/sitecustomize.py",
    "**/usercustomize.py",
    "**/*.pth",
    "**/.python-version",
    "**/uv.toml",
    "**/Makefile",
    "**/GNUmakefile",
    "**/setup.py",
)
"""§2.2 step 7's denylist, refused for every class (§3) [BL-3].

All entries match at any depth. The repo map's check script is added
per repository by :func:`is_denylisted`. ``setup.py`` is not in the
design's list; it is added because ``uv sync`` (which runs with
network, before the offline checks) may execute it while building the
project, which is the same hole ``pyproject.toml`` closes.
``GNUmakefile`` is the other name ``make`` reads.
"""

DOCS_SUFFIXES: frozenset[str] = frozenset(
    {
        ".md", ".markdown", ".rst", ".txt", ".adoc",
        ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp",
    }
)  # fmt: skip
"""File suffixes a ``docs/**`` path may have and still count as docs."""


def _clean(path: str) -> str | None:
    """The path with any leading ``./`` removed, or None if unsafe."""
    while path.startswith("./"):
        path = path[2:]
    if not path or path.startswith("/") or "\\" in path or "\0" in path:
        return None
    if any(part in ("", ".", "..") for part in path.split("/")):
        return None
    return path


def _matches(path: str, patterns: Iterable[str]) -> bool:
    pure = PurePosixPath(path)
    return any(pure.full_match(p, case_sensitive=False) for p in patterns)


def is_unsafe(path: str) -> bool:
    """True if ``path`` is not a plain repository-relative path."""
    return _clean(path) is None


def is_protected(path: str) -> bool:
    """True if ``path`` matches §2.4's protected paths, or is unsafe."""
    clean = _clean(path)
    return clean is None or _matches(clean, PROTECTED_PATHS)


def is_denylisted(path: str, check_script: str) -> bool:
    """True if ``path`` is on §2.2 step 7's denylist, or is unsafe.

    ``check_script`` is the check script named in the repo map, as a
    repository-relative path; it matches that exact path (compared
    case-insensitively). It must not be empty: a repo map that names no
    check script fails readiness sign 1 long before verify.
    """
    script = _clean(check_script)
    if script is None:
        raise ValueError(f"check_script is not a safe path: {check_script!r}")
    clean = _clean(path)
    if clean is None:
        return True
    return clean.casefold() == script.casefold() or _matches(
        clean, DIFF_DENYLIST
    )


def is_test_path(path: str) -> bool:
    """True for test files: under a ``tests``/``test`` directory at any
    depth, or named ``test_*.py`` or ``*_test.py``."""
    clean = _clean(path)
    if clean is None:
        return False
    parts = clean.casefold().split("/")
    if any(part in ("tests", "test") for part in parts[:-1]):
        return True
    name = parts[-1]
    return name.endswith(".py") and (
        name.startswith("test_") or name.endswith("_test.py")
    )


def is_docs_path(path: str) -> bool:
    """True for §3's docs paths: ``docs/**`` or ``*.md``, but not
    ``CLAUDE.md`` anywhere.

    Decisions where the design is silent, all fail-closed:

    * ``*.md`` matches at any depth (git pathspec semantics).
    * A ``docs/**`` file counts only if its suffix is in
      :data:`DOCS_SUFFIXES`, because §3 says docs make "no code edits"
      and §2.3 keeps auto-merge free of executable code; so
      ``docs/conf.py`` or ``docs/Makefile`` is not docs.
    * Protected or denylisted paths are never docs (for example
      ``.claude/commands/x.md``, ``.github/README.md`` or
      ``docs/CODEOWNERS``).
    """
    clean = _clean(path)
    if clean is None or is_protected(clean):
        return False
    if _matches(clean, DIFF_DENYLIST):
        return False
    suffix = PurePosixPath(clean).suffix.casefold()
    if suffix == ".md":
        return True
    under_docs = clean.casefold().startswith("docs/")
    return under_docs and suffix in DOCS_SUFFIXES


def risk_for(task_class: TaskClass, changed_paths: Iterable[str]) -> Risk:
    """The class's risk (§3), raised to high by any protected path."""
    if any(is_protected(path) for path in changed_paths):
        return Risk.HIGH
    return CLASS_RISK[TaskClass(task_class)]


def auto_merge_eligible(
    task_class: TaskClass, changed_paths: Iterable[str]
) -> bool:
    """Whether a change may skip Gate 2, as far as class and paths go.

    §2.3: in v1 only ``docs`` is eligible, and every changed path must
    be a docs path (:func:`is_docs_path`). An empty change is not
    eligible. The repo's earned ``auto_merge`` list is checked
    elsewhere, from the factory's table; this is only the half of the
    rule that depends on the change itself.
    """
    paths = list(changed_paths)
    if TaskClass(task_class) is not TaskClass.DOCS or not paths:
        return False
    return all(is_docs_path(path) for path in paths)


# --- diff policy -----------------------------------------------------------


class FileStatus(StrEnum):
    """How a file changed, as ``git diff --name-status`` reports it."""

    ADDED = "added"
    MODIFIED = "modified"
    DELETED = "deleted"
    RENAMED = "renamed"


class ChangedFile(BaseModel):
    """One file of a patch: its path, line counts and status.

    ``old_path`` is the path before a rename and is required for
    ``renamed``: a rename removes the old path, so every rule below
    checks both paths.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")
    path: str = Field(min_length=1)
    added: int = Field(ge=0)
    deleted: int = Field(ge=0)
    status: FileStatus
    old_path: str | None = None

    @model_validator(mode="after")
    def _rename_has_old_path(self) -> Self:
        if (self.status is FileStatus.RENAMED) != (self.old_path is not None):
            raise ValueError("old_path is required for, and only for, renamed")
        return self

    @property
    def paths(self) -> tuple[str, ...]:
        """Every path this change touches (both sides of a rename)."""
        if self.old_path is None:
            return (self.path,)
        return (self.old_path, self.path)


class ViolationCode(StrEnum):
    """Why a diff failed the policy of §2.2 step 7 and §3."""

    UNSAFE_PATH = "unsafe-path"
    PROTECTED_PATH = "protected-path"
    DENYLISTED = "denylisted"
    TOO_MANY_FILES = "too-many-files"
    TOO_MANY_LINES = "too-many-lines"
    TESTS_SHRANK = "tests-shrank"
    NO_NEW_TESTS = "no-new-tests"
    TEST_EDIT = "test-edit"
    SOURCE_EDIT = "source-edit"
    NON_DOCS_EDIT = "non-docs-edit"
    UNFLAGGED_FILE = "unflagged-file"


VIOLATION_REFUSAL: dict[ViolationCode, Refusal] = {
    ViolationCode.UNSAFE_PATH: Refusal.R_HIGH_RISK,
    ViolationCode.PROTECTED_PATH: Refusal.R_HIGH_RISK,
    ViolationCode.DENYLISTED: Refusal.R_HIGH_RISK,
    ViolationCode.TOO_MANY_FILES: Refusal.R_LARGE,
    ViolationCode.TOO_MANY_LINES: Refusal.R_LARGE,
}
"""Violations that refuse the item outright.

§3 refuses protected paths with ``R-HIGH-RISK`` and refuses the
denylist "for every class" without naming a code; the denylist uses
``R-HIGH-RISK`` too, as do unsafe paths. Size limits map to
``R-LARGE``. Every other violation fails the verify round, which loops
to Implement (max 2 rounds, §2.2 step 7).
"""


class Violation(BaseModel):
    """One broken diff-policy rule, with the path it concerns if any."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    code: ViolationCode
    message: str
    path: str | None = None

    @property
    def refusal(self) -> Refusal | None:
        """The refusal this violation ends the item with, if any."""
        return VIOLATION_REFUSAL.get(self.code)


def refusal_of(violations: Iterable[Violation]) -> Refusal | None:
    """The refusal for a set of violations: ``R-HIGH-RISK`` before
    ``R-LARGE``; None if every violation can be reworked."""
    found = {v.refusal for v in violations}
    for refusal in (Refusal.R_HIGH_RISK, Refusal.R_LARGE):
        if refusal in found:
            return refusal
    return None


SMALL_FEATURE_MAX_FILES = 5
"""§3: a ``small-feature`` touches at most five files, whatever the
per-class budget in ``factory.toml`` says."""


def diff_policy(
    task_class: TaskClass,
    changed: list[ChangedFile],
    *,
    check_script: str,
    max_files: int,
    max_lines: int,
    tests_before: int,
    tests_after: int,
    flagged: set[str] | None = None,
) -> list[Violation]:
    """Every rule the patch breaks, before any of its code runs.

    §2.2 step 7 and §3. An empty list means the diff may be checked.
    Rules, in the order they are reported:

    1. Paths: an unsafe path, a protected path (§2.4) or a denylisted
       path (§2.2 step 7, plus ``check_script``) is a violation for
       every class. Both sides of a rename are checked.
    2. Size: more than ``max_files`` files, or more than ``max_lines``
       added plus deleted lines. ``small-feature`` is also capped at
       :data:`SMALL_FEATURE_MAX_FILES`.
    3. Test count: ``tests_after`` below ``tests_before`` is a
       violation for every class; ``test`` must also add tests
       (§3: "new tests pass").
    4. Class scope, the design's "no test edits outside ``test``":

       * ``test`` may touch only test paths (§3: "no source edits").
       * ``bug`` may touch source, and may add or modify test files,
         since its repro test must fail on base and pass on head (§3);
         it may not delete or rename a test file.
       * ``docs`` may touch only docs paths (:func:`is_docs_path`).
       * ``lint-types`` may touch only paths in ``flagged`` (required
         for that class), and no test files.
       * ``deps-fix`` and ``small-feature`` may touch source, but no
         test files (added, modified or deleted): the factory's own
         checks and holdouts judge them, so they need no new tests.

    Raises ValueError for negative limits or counts, an empty
    ``check_script``, or ``lint-types`` without ``flagged``.
    """
    task_class = TaskClass(task_class)
    if min(max_files, max_lines, tests_before, tests_after) < 0:
        raise ValueError("limits and test counts must not be negative")
    if task_class is TaskClass.LINT_TYPES and flagged is None:
        raise ValueError("lint-types needs the checker's flagged files")
    if _clean(check_script) is None:
        raise ValueError(f"check_script is not a safe path: {check_script!r}")
    violations: list[Violation] = []
    seen: set[tuple[ViolationCode, str | None]] = set()

    def add(code: ViolationCode, message: str, path: str | None) -> None:
        if (code, path) not in seen:
            seen.add((code, path))
            violations.append(Violation(code=code, message=message, path=path))

    for change in changed:
        for path in change.paths:
            if is_unsafe(path):
                add(ViolationCode.UNSAFE_PATH, f"unsafe path {path!r}", path)
                continue
            if is_protected(path):
                add(
                    ViolationCode.PROTECTED_PATH,
                    f"{path} is a protected path (§2.4)",
                    path,
                )
            if is_denylisted(path, check_script):
                add(
                    ViolationCode.DENYLISTED,
                    f"{path} is on verify's denylist (§2.2 step 7)",
                    path,
                )

    file_cap = max_files
    if task_class is TaskClass.SMALL_FEATURE:
        file_cap = min(file_cap, SMALL_FEATURE_MAX_FILES)
    if len(changed) > file_cap:
        add(
            ViolationCode.TOO_MANY_FILES,
            f"{len(changed)} files changed; the limit is {file_cap}",
            None,
        )
    lines = sum(change.added + change.deleted for change in changed)
    if lines > max_lines:
        add(
            ViolationCode.TOO_MANY_LINES,
            f"{lines} lines changed; the limit is {max_lines}",
            None,
        )

    if tests_after < tests_before:
        add(
            ViolationCode.TESTS_SHRANK,
            f"test count fell from {tests_before} to {tests_after}",
            None,
        )
    elif task_class is TaskClass.TEST and tests_after == tests_before:
        add(
            ViolationCode.NO_NEW_TESTS,
            f"a test task must add tests; count stayed at {tests_after}",
            None,
        )

    allowed = {_clean(p) for p in flagged or ()} - {None}
    for change in changed:
        for path in change.paths:
            if is_unsafe(path):
                continue
            _scope(task_class, change, path, allowed, add)
    return violations


def _scope(
    task_class: TaskClass,
    change: ChangedFile,
    path: str,
    flagged: set[str | None],
    add: Callable[[ViolationCode, str, str | None], None],
) -> None:
    """Rule 4 of :func:`diff_policy` for one path of one change."""
    test = is_test_path(path)
    if task_class is TaskClass.TEST:
        if not test:
            add(
                ViolationCode.SOURCE_EDIT,
                f"a test task may not edit non-test file {path}",
                path,
            )
        return
    if task_class is TaskClass.BUG:
        removes = change.status in (FileStatus.DELETED, FileStatus.RENAMED)
        if test and removes:
            verb = (
                "delete" if change.status is FileStatus.DELETED else "rename"
            )
            add(
                ViolationCode.TEST_EDIT,
                f"a bug task may not {verb} test file {path}",
                path,
            )
        return
    if test:
        add(
            ViolationCode.TEST_EDIT,
            f"a {task_class} task may not touch test file {path}",
            path,
        )
    if task_class is TaskClass.DOCS and not is_docs_path(path):
        add(
            ViolationCode.NON_DOCS_EDIT,
            f"a docs task may not edit non-docs file {path}",
            path,
        )
    if task_class is TaskClass.LINT_TYPES and _clean(path) not in flagged:
        add(
            ViolationCode.UNFLAGGED_FILE,
            f"{path} was not flagged by the checker",
            path,
        )


# --- readiness -------------------------------------------------------------


class ReadinessLevel(IntEnum):
    """Readiness audit levels (§3). ``NONE`` is below L1."""

    NONE = 0
    L1 = 1
    L2 = 2
    L3 = 3


READINESS_SIGNS: dict[ReadinessLevel, tuple[int, ...]] = {
    ReadinessLevel.L1: tuple(range(1, 9)),  # files
    ReadinessLevel.L2: (9, 10, 11),  # runtime
    ReadinessLevel.L3: (12, 13, 14, 15, 16),  # governance
}
"""Which of the sixteen signs belong to each level (§3 table)."""


def readiness_level(signs: Mapping[int, bool]) -> ReadinessLevel:
    """The highest level reached; §3: "80% of a level unlocks the next".

    Read as: a repo is at level N when, for every level from L1 to N, at
    least 80% of that level's signs pass (integer arithmetic, so exactly
    80% counts). L1 needs 7 of 8, L2 all 3 (2 of 3 is 67%), L3 4 of 5.
    A sign missing from ``signs`` counts as failed. A sign number
    outside 1-16 is a ValueError.
    """
    unknown = set(signs) - set(range(1, 17))
    if unknown:
        raise ValueError(f"unknown readiness signs: {sorted(unknown)}")
    reached = ReadinessLevel.NONE
    for level, numbers in READINESS_SIGNS.items():
        passed = sum(1 for n in numbers if signs.get(n, False))
        if passed * 5 < len(numbers) * 4:
            break
        reached = level
    return reached


def allowed_classes(level: int) -> frozenset[TaskClass]:
    """The classes a repo at ``level`` may run (§3 "Unlocks").

    Below L2: none (``R-NOT-READY``). L2: all but ``small-feature``.
    L3: all.
    """
    if level >= ReadinessLevel.L3:
        return frozenset(TaskClass)
    if level >= ReadinessLevel.L2:
        return frozenset(TaskClass) - {TaskClass.SMALL_FEATURE}
    return frozenset()


def readiness_refusal(task_class: TaskClass, level: int) -> Refusal | None:
    """``R-NOT-READY`` if the repo's level does not unlock the class."""
    if TaskClass(task_class) in allowed_classes(level):
        return None
    return Refusal.R_NOT_READY
