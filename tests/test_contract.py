"""The task contract (DESIGN.md §2.2 step 7, §2.3, §2.4, §3)."""

import pytest
from pydantic import ValidationError

from changeworks.contract import (
    CLASS_RISK,
    DIFF_DENYLIST,
    PROTECTED_PATHS,
    SMALL_FEATURE_MAX_FILES,
    ChangedFile,
    FileStatus,
    ReadinessLevel,
    Refusal,
    Risk,
    RunStop,
    TaskClass,
    Violation,
    ViolationCode,
    allowed_classes,
    auto_merge_eligible,
    diff_policy,
    is_denylisted,
    is_docs_path,
    is_protected,
    is_test_path,
    is_unsafe,
    readiness_level,
    readiness_refusal,
    refusal_of,
    risk_for,
)

CHECK = "scripts/check.sh"


def change(
    path: str,
    status: str = "modified",
    added: int = 1,
    deleted: int = 0,
    old_path: str | None = None,
) -> ChangedFile:
    return ChangedFile(
        path=path,
        added=added,
        deleted=deleted,
        status=FileStatus(status),
        old_path=old_path,
    )


def policy(
    task_class: TaskClass,
    changed: list[ChangedFile],
    *,
    max_files: int = 10,
    max_lines: int = 400,
    tests_before: int = 10,
    tests_after: int = 10,
    flagged: set[str] | None = None,
) -> list[Violation]:
    return diff_policy(
        task_class,
        changed,
        check_script=CHECK,
        max_files=max_files,
        max_lines=max_lines,
        tests_before=tests_before,
        tests_after=tests_after,
        flagged=flagged,
    )


def codes(violations: list[Violation]) -> set[ViolationCode]:
    return {v.code for v in violations}


# --- enums -----------------------------------------------------------------


def test_six_classes_with_lint_types_value() -> None:
    assert [c.value for c in TaskClass] == [
        "bug", "test", "docs", "lint-types", "deps-fix", "small-feature",
    ]  # fmt: skip
    assert TaskClass("lint-types") is TaskClass.LINT_TYPES


def test_eleven_refusal_codes() -> None:
    assert {r.value for r in Refusal} == {
        "R-SECURITY", "R-INFRA", "R-DATA", "R-PERF", "R-AMBIGUOUS",
        "R-EXTERNAL", "R-LARGE", "R-UI-UNVERIFIABLE", "R-NOT-READY",
        "R-UNTRUSTED", "R-HIGH-RISK",
    }  # fmt: skip


def test_seven_run_stops() -> None:
    assert {s.value for s in RunStop} == {
        "budget_exceeded", "monthly_budget", "ci_rounds", "review_block",
        "approval_timeout", "throttled", "paused",
    }  # fmt: skip


@pytest.mark.parametrize(
    ("task_class", "risk"),
    [
        (TaskClass.BUG, Risk.MEDIUM),
        (TaskClass.TEST, Risk.LOW),
        (TaskClass.DOCS, Risk.LOW),
        (TaskClass.LINT_TYPES, Risk.LOW),
        (TaskClass.DEPS_FIX, Risk.MEDIUM),
        (TaskClass.SMALL_FEATURE, Risk.MEDIUM),
    ],
)
def test_class_risk_map(task_class: TaskClass, risk: Risk) -> None:
    assert CLASS_RISK[task_class] is risk
    assert risk_for(task_class, ["src/app.py"]) is risk


def test_every_class_has_a_risk() -> None:
    assert set(CLASS_RISK) == set(TaskClass)


# --- protected paths -------------------------------------------------------

PROTECTED = [
    ".github/workflows/x.yml",
    ".github/dependabot.yml",
    ".github/CODEOWNERS",
    ".github",
    ".claude/settings.json",
    ".claude/commands/fix.md",
    ".claude/skills/x/SKILL.md",
    "pkg/.claude/settings.local.json",
    ".mcp.json",
    "sub/.mcp.json",
    "CLAUDE.md",
    "docs/CLAUDE.md",
    "src/pkg/deep/CLAUDE.md",
    "claude.md",
    "CLAUDE.local.md",
    "CODEOWNERS",
    "docs/CODEOWNERS",
    "factory.toml",
    "uv.lock",
    "poetry.lock",
    "Pipfile.lock",
    "package-lock.json",
    "web/package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "Cargo.lock",
    "go.sum",
    "infra/stacks/core.py",
    "cdk.json",
    "./.github/workflows/ci.yml",
]


@pytest.mark.parametrize("path", PROTECTED)
def test_protected(path: str) -> None:
    assert is_protected(path)


NOT_PROTECTED = [
    "src/app.py",
    "README.md",
    "docs/guide.md",
    "tests/test_app.py",
    "src/infra/db.py",
    "github/notes.md",
    "claude/notes.md",
    "MY_CLAUDE.md",
    "src/unlock.py",
    "pyproject.toml",
]


@pytest.mark.parametrize("path", NOT_PROTECTED)
def test_not_protected(path: str) -> None:
    assert not is_protected(path)


@pytest.mark.parametrize(
    "path",
    ["", "/etc/passwd", "../x.py", "src/../.github/x", "a//b", "a\\b", "a/"],
)
def test_unsafe_paths_count_as_protected(path: str) -> None:
    assert is_unsafe(path)
    assert is_protected(path)


def test_protected_list_names_the_design_entries() -> None:
    for entry in (
        "**/.github/**",
        "**/.claude/**",
        "**/.mcp.json",
        "**/CLAUDE.md",
        "**/factory.toml",
        "infra/**",
    ):
        assert entry in PROTECTED_PATHS


@pytest.mark.parametrize("task_class", list(TaskClass))
def test_any_protected_path_raises_every_class_to_high(
    task_class: TaskClass,
) -> None:
    paths = ["src/app.py", ".github/workflows/x.yml"]
    assert risk_for(task_class, paths) is Risk.HIGH


def test_risk_with_no_paths_is_the_class_risk() -> None:
    assert risk_for(TaskClass.DOCS, []) is Risk.LOW


# --- denylist --------------------------------------------------------------

DENIED = [
    "conftest.py",
    "tests/conftest.py",
    "src/pkg/sub/conftest.py",
    ".github/workflows/x.yml",
    ".gitlab-ci.yml",
    ".circleci/config.yml",
    ".pre-commit-config.yaml",
    "Jenkinsfile",
    "uv.lock",
    "poetry.lock",
    "package-lock.json",
    "pytest.ini",
    "tox.ini",
    "setup.cfg",
    "pyproject.toml",
    "sub/pyproject.toml",
    "noxfile.py",
    "sitecustomize.py",
    "src/sitecustomize.py",
    "usercustomize.py",
    "pkg/x.pth",
    "x.pth",
    ".python-version",
    "uv.toml",
    "Makefile",
    "docs/Makefile",
    "makefile",
    "GNUmakefile",
    "setup.py",
    CHECK,
    "./scripts/check.sh",
    "Scripts/Check.sh",
]


@pytest.mark.parametrize("path", DENIED)
def test_denylisted(path: str) -> None:
    assert is_denylisted(path, CHECK)


@pytest.mark.parametrize(
    "path",
    [
        "src/app.py",
        "scripts/other.sh",
        "check.sh",
        "tests/test_conftest.py",
        "src/pth.py",
        "docs/guide.md",
    ],
)
def test_not_denylisted(path: str) -> None:
    assert not is_denylisted(path, CHECK)


def test_check_script_is_per_repo() -> None:
    assert is_denylisted("bin/verify", "bin/verify")
    assert not is_denylisted("bin/verify", CHECK)


@pytest.mark.parametrize("script", ["", "../check.sh", "/check.sh"])
def test_check_script_must_be_a_safe_path(script: str) -> None:
    with pytest.raises(ValueError):
        is_denylisted("src/app.py", script)


def test_denylist_names_the_design_entries() -> None:
    for entry in (
        "**/conftest.py",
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
    ):
        assert entry in DIFF_DENYLIST


# --- test and docs paths ---------------------------------------------------


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("tests/test_app.py", True),
        ("tests/fixtures/data.json", True),
        ("test/unit/helpers.py", True),
        ("src/pkg/tests/test_x.py", True),
        ("src/test_utils.py", True),
        ("src/pkg/app_test.py", True),
        ("src/app.py", False),
        ("src/testing.py", False),
        ("docs/tests.md", False),
        ("../tests/x.py", False),
    ],
)
def test_is_test_path(path: str, expected: bool) -> None:
    assert is_test_path(path) is expected


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("README.md", True),
        ("CONTRIBUTING.md", True),
        ("src/pkg/README.md", True),
        ("docs/guide.md", True),
        ("docs/api/index.rst", True),
        ("docs/img/flow.png", True),
        ("docs/notes.txt", True),
        ("CLAUDE.md", False),
        ("docs/CLAUDE.md", False),
        ("pkg/claude.md", False),
        ("CLAUDE.local.md", False),
        (".claude/commands/fix.md", False),
        (".github/PULL_REQUEST_TEMPLATE.md", False),
        ("docs/CODEOWNERS", False),
        ("docs/conf.py", False),
        ("docs/Makefile", False),
        ("docs/hooks.js", False),
        ("docs/conftest.py", False),
        ("src/app.py", False),
        ("notes.txt", False),
        ("../README.md", False),
    ],
)
def test_is_docs_path(path: str, expected: bool) -> None:
    assert is_docs_path(path) is expected


# --- auto-merge eligibility ------------------------------------------------


@pytest.mark.parametrize(
    "paths",
    [
        ["README.md"],
        ["docs/guide.md"],
        ["docs/guide.md", "docs/img/a.png", "src/pkg/README.md"],
    ],
)
def test_docs_only_change_is_eligible(paths: list[str]) -> None:
    assert auto_merge_eligible(TaskClass.DOCS, paths)


@pytest.mark.parametrize(
    "paths",
    [
        [],
        ["CLAUDE.md"],
        ["docs/guide.md", "docs/CLAUDE.md"],
        ["README.md", "src/app.py"],
        ["docs/conf.py"],
        [".claude/commands/fix.md"],
        ["docs/CODEOWNERS"],
        ["../README.md"],
    ],
)
def test_docs_change_with_a_non_docs_path_is_not_eligible(
    paths: list[str],
) -> None:
    assert not auto_merge_eligible(TaskClass.DOCS, paths)


@pytest.mark.parametrize(
    "task_class", [c for c in TaskClass if c is not TaskClass.DOCS]
)
def test_only_docs_is_eligible_in_v1(task_class: TaskClass) -> None:
    assert not auto_merge_eligible(task_class, ["README.md"])


# --- ChangedFile -----------------------------------------------------------


def test_rename_needs_old_path() -> None:
    with pytest.raises(ValidationError):
        ChangedFile(path="a.py", added=0, deleted=0, status="renamed")
    with pytest.raises(ValidationError):
        ChangedFile(
            path="a.py", added=0, deleted=0, status="added", old_path="b"
        )
    renamed = change("b.py", "renamed", old_path="a.py")
    assert renamed.paths == ("a.py", "b.py")


def test_line_counts_cannot_be_negative() -> None:
    with pytest.raises(ValidationError):
        ChangedFile(path="a.py", added=-1, deleted=0, status="added")


# --- diff policy: paths ----------------------------------------------------


@pytest.mark.parametrize("task_class", list(TaskClass))
def test_protected_path_is_refused_for_every_class(
    task_class: TaskClass,
) -> None:
    found = policy(
        task_class,
        [change(".claude/settings.json")],
        flagged={".claude/settings.json"},
    )
    assert ViolationCode.PROTECTED_PATH in codes(found)
    assert refusal_of(found) is Refusal.R_HIGH_RISK


@pytest.mark.parametrize("task_class", list(TaskClass))
@pytest.mark.parametrize(
    "path",
    ["tests/conftest.py", "src/sitecustomize.py", "pkg/x.pth", CHECK],
)
def test_denylist_is_refused_for_every_class(
    task_class: TaskClass, path: str
) -> None:
    found = policy(task_class, [change(path)], tests_after=11, flagged={path})
    assert ViolationCode.DENYLISTED in codes(found)
    assert refusal_of(found) is Refusal.R_HIGH_RISK


def test_lockfile_is_both_protected_and_denylisted() -> None:
    found = policy(TaskClass.DEPS_FIX, [change("uv.lock")])
    assert codes(found) == {
        ViolationCode.PROTECTED_PATH,
        ViolationCode.DENYLISTED,
    }


def test_rename_away_from_a_denylisted_path_is_caught() -> None:
    renamed = change("tests/helpers.py", "renamed", old_path="conftest.py")
    found = policy(TaskClass.BUG, [renamed])
    assert [v.path for v in found if v.code is ViolationCode.DENYLISTED] == [
        "conftest.py"
    ]


def test_unsafe_path_is_refused() -> None:
    found = policy(TaskClass.BUG, [change("../outside.py")])
    assert codes(found) == {ViolationCode.UNSAFE_PATH}
    assert found[0].refusal is Refusal.R_HIGH_RISK


# --- diff policy: size and test count --------------------------------------


def test_clean_bug_fix_passes() -> None:
    found = policy(
        TaskClass.BUG,
        [
            change("src/app.py", added=5, deleted=2),
            change("tests/test_app.py", added=12),
        ],
        tests_after=11,
    )
    assert found == []


def test_file_limit() -> None:
    changed = [change(f"src/m{i}.py") for i in range(4)]
    assert policy(TaskClass.BUG, changed, max_files=4) == []
    found = policy(TaskClass.BUG, changed, max_files=3)
    assert codes(found) == {ViolationCode.TOO_MANY_FILES}
    assert refusal_of(found) is Refusal.R_LARGE


def test_line_limit_counts_added_and_deleted() -> None:
    changed = [change("src/a.py", added=60, deleted=40)]
    assert policy(TaskClass.BUG, changed, max_lines=100) == []
    found = policy(TaskClass.BUG, changed, max_lines=99)
    assert codes(found) == {ViolationCode.TOO_MANY_LINES}
    assert found[0].refusal is Refusal.R_LARGE


def test_small_feature_is_capped_at_five_files() -> None:
    assert SMALL_FEATURE_MAX_FILES == 5
    five = [change(f"src/m{i}.py") for i in range(5)]
    six = [*five, change("src/m5.py")]
    assert policy(TaskClass.SMALL_FEATURE, five, max_files=20) == []
    found = policy(TaskClass.SMALL_FEATURE, six, max_files=20)
    assert codes(found) == {ViolationCode.TOO_MANY_FILES}
    assert policy(TaskClass.BUG, six, max_files=20) == []


@pytest.mark.parametrize("task_class", list(TaskClass))
def test_test_count_must_not_shrink(task_class: TaskClass) -> None:
    found = policy(
        task_class,
        [change("README.md")],
        tests_before=10,
        tests_after=9,
        flagged={"README.md"},
    )
    assert ViolationCode.TESTS_SHRANK in codes(found)
    assert refusal_of(found) is None


def test_test_task_must_add_tests() -> None:
    changed = [change("tests/test_app.py", "added", added=20)]
    found = policy(TaskClass.TEST, changed, tests_after=10)
    assert codes(found) == {ViolationCode.NO_NEW_TESTS}
    assert policy(TaskClass.TEST, changed, tests_after=13) == []


def test_negative_limits_are_rejected() -> None:
    with pytest.raises(ValueError):
        policy(TaskClass.BUG, [], max_files=-1)
    with pytest.raises(ValueError):
        policy(TaskClass.BUG, [], tests_after=-1)


def test_empty_check_script_is_rejected() -> None:
    with pytest.raises(ValueError):
        diff_policy(
            TaskClass.BUG,
            [],
            check_script="",
            max_files=1,
            max_lines=1,
            tests_before=0,
            tests_after=0,
        )


# --- diff policy: class scope ----------------------------------------------


def test_test_class_touches_only_tests() -> None:
    ok = [
        change("tests/test_new.py", "added", added=30),
        change("tests/fixtures/data.json", "added"),
    ]
    assert policy(TaskClass.TEST, ok, tests_after=12) == []
    found = policy(
        TaskClass.TEST,
        [*ok, change("src/app.py")],
        tests_after=12,
    )
    assert codes(found) == {ViolationCode.SOURCE_EDIT}
    assert found[0].path == "src/app.py"
    assert refusal_of(found) is None


@pytest.mark.parametrize("status", ["added", "modified"])
def test_bug_may_add_or_modify_tests(status: str) -> None:
    changed = [change("src/app.py"), change("tests/test_app.py", status)]
    assert policy(TaskClass.BUG, changed, tests_after=11) == []


@pytest.mark.parametrize("status", ["deleted", "renamed"])
def test_bug_may_not_delete_or_rename_tests(status: str) -> None:
    old = "tests/test_old.py" if status == "renamed" else None
    changed = [change("tests/test_app.py", status, old_path=old)]
    found = policy(TaskClass.BUG, changed)
    assert codes(found) == {ViolationCode.TEST_EDIT}


@pytest.mark.parametrize(
    "task_class",
    [TaskClass.DEPS_FIX, TaskClass.SMALL_FEATURE, TaskClass.LINT_TYPES],
)
@pytest.mark.parametrize("status", ["added", "modified", "deleted"])
def test_other_classes_may_not_touch_tests(
    task_class: TaskClass, status: str
) -> None:
    path = "tests/test_app.py"
    found = policy(
        task_class, [change(path, status)], tests_after=12, flagged={path}
    )
    assert codes(found) == {ViolationCode.TEST_EDIT}


@pytest.mark.parametrize(
    "task_class", [TaskClass.DEPS_FIX, TaskClass.SMALL_FEATURE]
)
def test_source_classes_may_edit_source(task_class: TaskClass) -> None:
    changed = [change("src/app.py"), change("src/new.py", "added")]
    assert policy(task_class, changed) == []


def test_docs_class_touches_only_docs() -> None:
    ok = [change("README.md"), change("docs/guide.md", "added")]
    assert policy(TaskClass.DOCS, ok) == []
    found = policy(TaskClass.DOCS, [*ok, change("src/app.py")])
    assert codes(found) == {ViolationCode.NON_DOCS_EDIT}
    found = policy(TaskClass.DOCS, [change("docs/conf.py")])
    assert codes(found) == {ViolationCode.NON_DOCS_EDIT}


def test_docs_class_editing_claude_md_is_refused() -> None:
    found = policy(TaskClass.DOCS, [change("docs/CLAUDE.md")])
    assert codes(found) == {
        ViolationCode.PROTECTED_PATH,
        ViolationCode.NON_DOCS_EDIT,
    }
    assert refusal_of(found) is Refusal.R_HIGH_RISK


def test_lint_types_touches_flagged_files_only() -> None:
    flagged = {"src/a.py", "./src/b.py"}
    ok = [change("src/a.py"), change("src/b.py")]
    assert policy(TaskClass.LINT_TYPES, ok, flagged=flagged) == []
    found = policy(
        TaskClass.LINT_TYPES, [*ok, change("src/c.py")], flagged=flagged
    )
    assert codes(found) == {ViolationCode.UNFLAGGED_FILE}
    assert found[0].path == "src/c.py"


def test_lint_types_needs_flagged() -> None:
    with pytest.raises(ValueError):
        policy(TaskClass.LINT_TYPES, [change("src/a.py")])


def test_violations_are_reported_once_per_path() -> None:
    found = policy(
        TaskClass.DOCS,
        [change("src/app.py"), change("src/app.py", "modified")],
    )
    assert len(found) == 1


def test_violation_without_refusal() -> None:
    v = Violation(code=ViolationCode.TEST_EDIT, message="m", path="t.py")
    assert v.refusal is None
    assert refusal_of([v]) is None
    assert refusal_of([]) is None


# --- readiness -------------------------------------------------------------


def signs(passing: set[int]) -> dict[int, bool]:
    return {n: n in passing for n in range(1, 17)}


ALL = set(range(1, 17))


def test_all_signs_reach_l3() -> None:
    assert readiness_level(signs(ALL)) is ReadinessLevel.L3


def test_no_signs_is_below_l1() -> None:
    assert readiness_level({}) is ReadinessLevel.NONE
    assert readiness_level(signs(set())) is ReadinessLevel.NONE


def test_l1_needs_seven_of_eight() -> None:
    # 7/8 = 87.5% passes; 6/8 = 75% fails.
    assert readiness_level(signs(set(range(1, 8)))) is ReadinessLevel.L1
    assert readiness_level(signs(set(range(1, 7)))) is ReadinessLevel.NONE


def test_l2_needs_all_three_runtime_signs() -> None:
    # 2/3 = 67% is below 80%.
    l1 = set(range(1, 9))
    assert readiness_level(signs(l1 | {9, 10, 11})) is ReadinessLevel.L2
    assert readiness_level(signs(l1 | {9, 10})) is ReadinessLevel.L1


def test_l3_at_exactly_eighty_percent() -> None:
    base = set(range(1, 12))
    assert readiness_level(signs(base | {12, 13, 14, 15})) is (
        ReadinessLevel.L3
    )
    assert readiness_level(signs(base | {12, 13, 14})) is ReadinessLevel.L2


def test_a_level_needs_every_level_below_it() -> None:
    governance = {9, 10, 11, 12, 13, 14, 15, 16}
    assert readiness_level(signs(governance | {1, 2, 3, 4, 5, 6})) is (
        ReadinessLevel.NONE
    )
    assert readiness_level(signs(set(range(1, 9)) | {12, 13, 14, 15, 16})) is (
        ReadinessLevel.L1
    )


def test_missing_signs_count_as_failed() -> None:
    present = {n: True for n in range(1, 12)}
    assert readiness_level(present) is ReadinessLevel.L2


@pytest.mark.parametrize("sign", [0, 17])
def test_unknown_sign_is_an_error(sign: int) -> None:
    with pytest.raises(ValueError):
        readiness_level({sign: True})


@pytest.mark.parametrize("level", [ReadinessLevel.NONE, ReadinessLevel.L1])
def test_below_l2_nothing_is_allowed(level: ReadinessLevel) -> None:
    assert allowed_classes(level) == frozenset()
    for task_class in TaskClass:
        assert readiness_refusal(task_class, level) is Refusal.R_NOT_READY


def test_l2_allows_all_but_small_feature() -> None:
    allowed = allowed_classes(ReadinessLevel.L2)
    assert allowed == frozenset(TaskClass) - {TaskClass.SMALL_FEATURE}
    assert readiness_refusal(TaskClass.SMALL_FEATURE, 2) is (
        Refusal.R_NOT_READY
    )
    assert readiness_refusal(TaskClass.BUG, 2) is None


def test_l3_allows_everything() -> None:
    assert allowed_classes(ReadinessLevel.L3) == frozenset(TaskClass)
    assert readiness_refusal(TaskClass.SMALL_FEATURE, 3) is None
