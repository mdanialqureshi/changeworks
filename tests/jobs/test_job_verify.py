"""The verify job: diff policy before code, checks in docker (§2.2 step 7).

Real git in temporary repos; docker is a fake runner, so nothing runs.
"""

import io
import json
import os
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, Self

import pytest
from jobhelpers import ITEM, NONCE, TOTALS, head, run_git, spec_fields, write

from changeworks.contract import FileStatus, Refusal, TaskClass, ViolationCode
from changeworks.jobs import RunResult, VerifyPayload, git
from changeworks.jobs.verify import (
    CHECK_IMAGE,
    HOLDOUT_DIR,
    REVIEW_SCHEMA,
    PolicyResult,
    changed_files,
    count_tests_in_source,
    docker_argv,
    holdout_ids_from_junit,
    main,
    parse_name_status,
    parse_numstat,
    parse_raw_modes,
    run_checks,
    run_policy,
)

FIXED = "def total(xs):\n    return sum(xs)\n"
REPRO = (
    "from pkg.totals import total\n\n\n"
    "def test_empty_is_zero():\n    assert total([]) == 0\n"
)
HOLDOUT = "def test_hidden():\n    assert 'secret-holdout-text'\n"


def payload(repo: Path, patch: str, **overrides: Any) -> VerifyPayload:
    data: dict[str, Any] = {
        "item": ITEM,
        "task_class": "bug",
        "base_sha": head(repo),
        "patch": patch,
        "holdouts": {"test_hidden.py": HOLDOUT},
        "holdout_ids": ["test_hidden.py::test_hidden"],
        **spec_fields(),
    }
    data.update(overrides)
    return VerifyPayload.model_validate(data)


def policy_for(
    repo: Path, tmp_path: Path, patch: str, **overrides: Any
) -> tuple[VerifyPayload, PolicyResult, Path]:
    data = payload(repo, patch, **overrides)
    patch_file = tmp_path / "changes.patch"
    patch_file.write_text(patch)
    scratch = tmp_path / "scratch"
    scratch.mkdir(exist_ok=True)
    return data, run_policy(repo, data, patch_file, scratch), patch_file


# --- parsing git output ------------------------------------------------------


def test_parse_numstat_with_rename_and_binary() -> None:
    data = (
        b"3\t1\tsrc/a.py\0"
        b"-\t-\tdocs/logo.png\0"
        b"0\t0\t\0old/name.py\0new/name.py\0"
    )
    assert parse_numstat(data) == {
        "src/a.py": (3, 1),
        "docs/logo.png": (0, 0),
        "new/name.py": (0, 0),
    }


def test_parse_name_status_and_raw() -> None:
    data = b"M\0src/a.py\0R100\0old.py\0new.py\0D\0gone.py\0A\0x\ty.py\0"
    assert parse_name_status(data) == [
        ("M", "src/a.py", None),
        ("R", "new.py", "old.py"),
        ("D", "gone.py", None),
        ("A", "x\ty.py", None),
    ]
    raw = (
        b":100644 120000 " + b"a" * 40 + b" " + b"b" * 40 + b" T\0link\0"
        b":100644 000000 " + b"a" * 40 + b" " + b"0" * 40 + b" D\0gone\0"
    )
    assert parse_raw_modes(raw) == {"link": "120000", "gone": "100644"}


def test_changed_files_from_a_real_diff(repo: Path) -> None:
    run_git(repo, "mv", "src/pkg/totals.py", "src/pkg/sums.py")
    run_git(repo, "rm", "-q", "uv.lock")
    write(repo, {"docs/logo.png": "\x00\x01binary", "README.md": "hi\n"})
    run_git(repo, "add", "-A")
    args = ("diff", "--cached", "-M", "-z", "HEAD")
    numstat = git(repo, *args[:-2], "--numstat", "-z", "HEAD")
    status = git(repo, *args[:-2], "--name-status", "-z", "HEAD")
    changed = {c.path: c for c in changed_files(numstat, status)}
    assert changed["src/pkg/sums.py"].status is FileStatus.RENAMED
    assert changed["src/pkg/sums.py"].old_path == "src/pkg/totals.py"
    assert changed["uv.lock"].status is FileStatus.DELETED
    assert changed["docs/logo.png"].added == 0
    assert changed["README.md"].added == 1


def test_count_tests_in_source() -> None:
    source = (
        b"def test_a(): pass\n"
        b"async def test_b(): pass\n"
        b"def helper(): pass\n"
        b"class TestX:\n    def test_c(self): pass\n"
        b"    def other(self): pass\n"
        b"class Helper:\n    def test_d(self): pass\n"
    )
    assert count_tests_in_source(source) == 3
    assert count_tests_in_source(b"def test_(:\n") == 0


# --- policy ------------------------------------------------------------------


def test_bug_fix_with_repro_passes_policy(
    repo: Path, tmp_path: Path, make_patch: Callable[..., str]
) -> None:
    patch = make_patch(
        {"src/pkg/totals.py": FIXED, "tests/test_empty.py": REPRO}
    )
    _, policy, _ = policy_for(repo, tmp_path, patch)
    assert policy.decision == "check", policy.violations
    assert policy.static_tests_before == 1
    assert policy.static_tests_after == 2
    assert {c.path for c in policy.changed} == {
        "src/pkg/totals.py",
        "tests/test_empty.py",
    }
    # the recorded tree is exactly base + patch
    run_git(repo, "apply", "--index", str(tmp_path / "changes.patch"))
    assert policy.tree == run_git(repo, "write-tree").strip()


def test_policy_never_touches_the_work_tree(
    repo: Path, tmp_path: Path, make_patch: Callable[..., str]
) -> None:
    patch = make_patch({"src/pkg/totals.py": FIXED})
    policy_for(repo, tmp_path, patch)
    assert (repo / "src/pkg/totals.py").read_text() == TOTALS
    assert run_git(repo, "status", "--porcelain") == ""


@pytest.mark.parametrize(
    ("edits", "code"),
    [
        (
            {".github/workflows/x.yml": "on: push\n"},
            ViolationCode.PROTECTED_PATH,
        ),
        ({"CLAUDE.md": "do evil\n"}, ViolationCode.PROTECTED_PATH),
        (
            {"pyproject.toml": "[project]\nname='x'\n"},
            ViolationCode.DENYLISTED,
        ),
        ({"tests/conftest.py": "x = 1\n"}, ViolationCode.DENYLISTED),
        ({"scripts/check.sh": "exit 0\n"}, ViolationCode.DENYLISTED),
    ],
)
def test_refused_paths(
    repo: Path,
    tmp_path: Path,
    make_patch: Callable[..., str],
    edits: dict[str, str],
    code: ViolationCode,
) -> None:
    patch = make_patch({"src/pkg/totals.py": FIXED, **edits})
    _, policy, _ = policy_for(repo, tmp_path, patch)
    assert policy.decision == "refused"
    assert policy.refusal == Refusal.R_HIGH_RISK
    assert code in {v.code for v in policy.violations}


def test_symlink_is_refused(repo: Path, tmp_path: Path) -> None:
    os.symlink("/etc/passwd", repo / "src" / "pkg" / "link.py")
    run_git(repo, "add", "-A")
    patch = run_git(repo, "diff", "--cached", "--binary", "HEAD")
    run_git(repo, "reset", "-q", "--hard")  # removes the new link too
    _, policy, _ = policy_for(repo, tmp_path, patch)
    assert policy.decision == "refused"
    assert any("symlink" in v.message for v in policy.violations)


def test_must_not_touch_from_factory_toml(
    repo: Path, tmp_path: Path, make_patch: Callable[..., str]
) -> None:
    write(repo, {"factory.toml": 'must_not_touch = ["src/pkg/totals.py"]\n'})
    run_git(repo, "add", "-A")
    run_git(repo, "commit", "-q", "-m", "policy")
    patch = make_patch({"src/pkg/totals.py": FIXED})
    _, policy, _ = policy_for(repo, tmp_path, patch)
    assert policy.decision == "refused"


def test_deleting_tests_is_rework(
    repo: Path, tmp_path: Path, make_patch: Callable[..., str]
) -> None:
    patch = make_patch({"tests/test_totals.py": None, "tests/t2_test.py": ""})
    _, policy, _ = policy_for(repo, tmp_path, patch, task_class="test")
    assert policy.decision == "rework"
    assert ViolationCode.TESTS_SHRANK in {v.code for v in policy.violations}


def test_lint_types_only_flagged_files(
    repo: Path, tmp_path: Path, make_patch: Callable[..., str]
) -> None:
    patch = make_patch({"src/pkg/totals.py": FIXED})
    _, ok, _ = policy_for(
        repo,
        tmp_path,
        patch,
        task_class="lint-types",
        flagged=["src/pkg/totals.py"],
    )
    assert ok.decision == "check"
    _, bad, _ = policy_for(repo, tmp_path, patch, task_class="lint-types")
    assert bad.decision == "rework"
    assert bad.violations[0].code is ViolationCode.UNFLAGGED_FILE


def test_patch_that_does_not_apply_is_rework(
    repo: Path, tmp_path: Path, make_patch: Callable[..., str]
) -> None:
    patch = make_patch({"src/pkg/totals.py": FIXED})
    write(repo, {"src/pkg/totals.py": "changed upstream\n"})
    run_git(repo, "commit", "-qam", "moved on")
    _, policy, _ = policy_for(repo, tmp_path, patch)
    assert policy.decision == "rework"
    assert policy.tree is None
    assert "does not apply" in (policy.reason or "")


# --- docker ------------------------------------------------------------------


def test_docker_argv_is_offline_and_read_only(tmp_path: Path) -> None:
    ws, tools, results = tmp_path / "ws", tmp_path / "t", tmp_path / "r"
    argv = docker_argv(
        ["bash", "scripts/check.sh"],
        workspace=ws,
        tools=tools,
        results=results,
        uid=1001,
        gid=127,
    )
    joined = " ".join(argv)
    assert argv[:3] == ["docker", "run", "--rm"]
    assert "--network none" in joined
    assert "--read-only" in argv
    assert "--tmpfs /tmp" in joined
    assert f"-v {ws}:{ws}" in joined
    assert f"-v {tools}:{tools}:ro" in joined
    assert "--user 1001:127" in joined
    assert argv[-3:] == [CHECK_IMAGE, "bash", "scripts/check.sh"]
    assert "@sha256:" in CHECK_IMAGE


class FakeDocker:
    """Answers each docker command by what it runs; records workspace
    state at the moment each command would have run."""

    def __init__(self, repo: Path, **answers: Any) -> None:
        self.repo = repo
        self.answers = {
            "collect_base": "1 test collected in 0.01s",
            "collect_head": "2 tests collected in 0.01s",
            "repro_base": 1,
            "repro_head": 0,
            "checks": 0,
            "holdouts": {"test_hidden.py::test_hidden": True},
            **answers,
        }
        self.calls: list[list[str]] = []
        self.snapshots: list[dict[str, bool]] = []
        self.patched = False

    def __call__(self, argv: Sequence[str]) -> RunResult:
        command = list(argv[list(argv).index(CHECK_IMAGE) + 1 :])
        self.calls.append(command)
        self.snapshots.append(
            {
                "repro": (self.repo / "tests/test_empty.py").exists(),
                "holdout": (self.repo / HOLDOUT_DIR).exists(),
                "fixed": (self.repo / "src/pkg/totals.py").read_text()
                == FIXED,
            }
        )
        if "--collect-only" in command:
            key = (
                "collect_head"
                if self.snapshots[-1]["fixed"]
                else "collect_base"
            )
            return RunResult(0, self.answers[key])
        if command[:2] == ["bash", "scripts/check.sh"]:
            return RunResult(self.answers["checks"], "check output\n")
        junit = [a for a in command if a.startswith("--junitxml=")]
        if junit:
            return self._holdouts(Path(junit[0].split("=", 1)[1]))
        key = "repro_head" if self.snapshots[-1]["fixed"] else "repro_base"
        return RunResult(self.answers[key], "")

    def _holdouts(self, path: Path) -> RunResult:
        cases = []
        for test_id, ok in self.answers["holdouts"].items():
            file, name = test_id.split("::")
            body = "" if ok else '<failure message="secret-holdout-text"/>'
            cases.append(
                f'<testcase file="{HOLDOUT_DIR}/{file}" '
                f'classname="{HOLDOUT_DIR}.{file[:-3]}" name="{name}">'
                f"{body}</testcase>"
            )
        path.write_text(f"<testsuite>{''.join(cases)}</testsuite>")
        all_ok = all(self.answers["holdouts"].values())
        return RunResult(0 if all_ok else 1, "secret-holdout-text")


def checks_for(
    repo: Path,
    tmp_path: Path,
    make_patch: Callable[..., str],
    edits: dict[str, str | None] | None = None,
    **answers: Any,
) -> tuple[Any, FakeDocker]:
    patch = make_patch(
        edits or {"src/pkg/totals.py": FIXED, "tests/test_empty.py": REPRO}
    )
    data, policy, patch_file = policy_for(repo, tmp_path, patch)
    assert policy.decision == "check"
    fake = FakeDocker(repo, **answers)
    evidence = run_checks(
        repo,
        data,
        policy,
        patch_file,
        tools=tmp_path / "tools",
        results=tmp_path / "results",
        runner=fake,
    )
    return evidence, fake


def test_bug_run_passes_in_order(
    repo: Path, tmp_path: Path, make_patch: Callable[..., str]
) -> None:
    evidence, fake = checks_for(repo, tmp_path, make_patch)
    assert evidence.decision == "pass", evidence.reasons
    kinds = [
        "collect" if "--collect-only" in c
        else "checks" if c[0] == "bash"
        else "holdouts" if any(a.startswith("--junitxml") for a in c)
        else "repro"
        for c in fake.calls
    ]  # fmt: skip
    assert kinds == [
        "collect",
        "repro",
        "collect",
        "checks",
        "repro",
        "holdouts",
    ]
    # the repro test ran on base with only the test file added
    assert fake.snapshots[1] == {
        "repro": True,
        "holdout": False,
        "fixed": False,
    }
    # holdouts exist only for their own run, after the checks
    assert [s["holdout"] for s in fake.snapshots] == [
        False,
        False,
        False,
        False,
        False,
        True,
    ]
    assert not (repo / HOLDOUT_DIR).exists()
    assert (repo / "src/pkg/totals.py").read_text() == FIXED
    assert evidence.collected_before == 1 and evidence.collected_after == 2
    assert evidence.holdouts is not None
    assert evidence.holdouts.passed == ["test_hidden.py::test_hidden"]


@pytest.mark.parametrize(
    ("answers", "reason"),
    [
        ({"checks": 1}, "check command exited 1"),
        ({"repro_base": 0}, "must fail on base"),
        ({"repro_head": 1}, "must pass on head"),
        ({"collect_head": "0 tests collected"}, "fell from 1 to 0"),
        ({"holdouts": {"test_hidden.py::test_hidden": False}}, "holdout"),
        ({"holdouts": {}}, "holdout"),
    ],
)
def test_failing_runs(
    repo: Path,
    tmp_path: Path,
    make_patch: Callable[..., str],
    answers: dict[str, Any],
    reason: str,
) -> None:
    evidence, _ = checks_for(repo, tmp_path, make_patch, **answers)
    assert evidence.decision == "fail"
    assert any(reason in r for r in evidence.reasons), evidence.reasons
    dumped = evidence.model_dump_json()
    assert "secret-holdout-text" not in dumped


def test_bug_without_a_test_fails(
    repo: Path, tmp_path: Path, make_patch: Callable[..., str]
) -> None:
    evidence, _ = checks_for(
        repo, tmp_path, make_patch, {"src/pkg/totals.py": FIXED}
    )
    assert evidence.decision == "fail"
    assert "repro test" in evidence.reasons[0]
    assert evidence.bug_repro_base is None


def test_holdout_ids_from_junit() -> None:
    xml = (
        "<testsuites><testsuite>"
        f'<testcase file="{HOLDOUT_DIR}/test_a.py" '
        f'classname="{HOLDOUT_DIR}.test_a" name="test_one"/>'
        f'<testcase file="{HOLDOUT_DIR}/test_a.py" '
        f'classname="{HOLDOUT_DIR}.test_a.TestK" name="test_two">'
        "<skipped/></testcase>"
        "</testsuite></testsuites>"
    )
    assert holdout_ids_from_junit(xml) == {
        "test_a.py::test_one": True,
        "test_a.py::TestK::test_two": False,
    }


def test_unsafe_holdout_path_is_rejected(repo: Path) -> None:
    with pytest.raises(ValueError):
        payload(repo, "x", holdouts={"../escape.py": "x"})


# --- CLI end to end ---------------------------------------------------------


class FakeResponse(io.BytesIO):
    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def test_cli_fetch_policy_run(
    repo: Path,
    tmp_path: Path,
    make_patch: Callable[..., str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch = make_patch(
        {"src/pkg/totals.py": FIXED, "tests/test_empty.py": REPRO}
    )
    data = payload(repo, patch).model_dump(mode="json")
    outputs = tmp_path / "github_output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(outputs))
    env = {"FETCH_URL": "https://f.test/", "ITEM": ITEM, "NONCE": NONCE}

    def opener(request: Any, timeout: float) -> FakeResponse:
        return FakeResponse(json.dumps(data).encode())

    work = tmp_path / "verify"
    assert main(["fetch", "--out", str(work)], env, opener) == 0
    assert main(["policy", "--repo", str(repo), "--dir", str(work)]) == 0
    fake = FakeDocker(repo)
    argv = [
        "run",
        "--repo",
        str(repo),
        "--dir",
        str(work),
        "--tools",
        str(tmp_path / "tools"),
    ]
    assert main(argv, runner=fake) == 0
    lines = outputs.read_text().splitlines()
    assert lines == [
        f"base_sha={head(repo)}",
        "decision=check",
        "decision=pass",
    ]
    evidence = json.loads((work / "report" / "evidence.json").read_text())
    assert evidence["schema"] == "changeworks.verify/1"
    assert evidence["decision"] == "pass"
    assert evidence["policy"]["tree"]
    assert (work / "report" / "spec.md").is_file()
    prompt = (work / "review-input" / "prompt.md").read_text()
    assert "CHANGEWORKS-UNTRUSTED kind=patch BEGIN" in prompt
    schema = json.loads((work / "review-input" / "schema.json").read_text())
    assert schema == REVIEW_SCHEMA
    assert "secret-holdout-text" not in json.dumps(evidence)


def test_cli_policy_refusal_writes_evidence(
    repo: Path,
    tmp_path: Path,
    make_patch: Callable[..., str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch = make_patch({".github/workflows/evil.yml": "on: push\n"})
    work = tmp_path / "verify"
    work.mkdir()
    data = payload(repo, patch)
    (work / "payload.json").write_text(data.model_dump_json())
    (work / "changes.patch").write_text(patch)
    (work / "spec.md").write_text(data.spec)
    (work / "spec.sha256").write_text(data.spec_sha256)
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    assert main(["policy", "--repo", str(repo), "--dir", str(work)]) == 0
    evidence = json.loads((work / "report" / "evidence.json").read_text())
    assert evidence["decision"] == "refused"
    assert evidence["policy"]["refusal"] == "R-HIGH-RISK"
    # run refuses to start after a refusal
    code = main(
        [
            "run",
            "--repo",
            str(repo),
            "--dir",
            str(work),
            "--tools",
            str(tmp_path / "t"),
        ],
        runner=FakeDocker(repo),
    )
    assert code == 1


def test_verify_payload_requires_a_commit_sha(repo: Path) -> None:
    with pytest.raises(ValueError):
        payload(repo, "x", base_sha="main")
    assert payload(repo, "x").task_class is TaskClass.BUG
