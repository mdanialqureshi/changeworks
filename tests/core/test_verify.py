"""Day 20: verification away from the implementer.

Every test makes a tiny git repository with a policy on `main` and a
change on a branch. The checks are shell one-liners, so no test needs uv,
the kit or a model.
"""

from pathlib import Path

import pytest
from pydantic import ValidationError

from changeworks.core.factory.spec import Spec
from changeworks.core.factory.verify import (
    POLICY,
    EvidencePacket,
    RepoPolicy,
    checkout,
    limits,
    read_policy,
    run_checks,
    verify,
)
from changeworks.core.factory.worktree import open_worktree
from changeworks.core.harness.goal import Check, Constraints
from changeworks.core.harness.repo import changed_lines, git, snapshot

RULES = """\
must_not_touch = [".factory/*", "check.sh"]
holdout_command = "sh tests/test_holdout.py"

[[checks]]
name = "the repository's own check"
command = "sh check.sh"
must_contain = "check: OK"
"""
LOOSE = 'tests_must_not_shrink = false\nholdout_command = "true"\n'
TESTS = "def test_one():\n    assert True\n\n\ndef test_two():\n    assert 2\n"
SPEC = Spec(
    title="Say yes",
    end_state="done.txt says yes.",
    acceptance=["done.txt says yes."],
    evidence=[Check(name="it says yes", command="grep -c yes done.txt")],
    constraints=Constraints(only_touch=["done.txt"], max_changed_lines=5),
)
ANYWHERE = SPEC.model_copy(
    update={"constraints": Constraints(only_touch=["*"], max_changed_lines=99)}
)


def make_repo(tmp_path) -> Path:
    """`main`: a policy, a check script, two tests. All committed."""
    repo = tmp_path / "practice"
    (repo / ".factory").mkdir(parents=True)
    (repo / "tests").mkdir()
    (repo / POLICY).write_text(RULES, encoding="utf-8")
    (repo / "check.sh").write_text("echo check: OK\n", encoding="utf-8")
    (repo / "tests" / "test_app.py").write_text(TESTS, encoding="utf-8")
    (repo / ".gitignore").write_text("*.log\n", encoding="utf-8")
    snapshot(repo)
    return repo


def change(repo: Path, files: dict[str, str]) -> Path:
    """A commit on the branch factory/W-01 that writes these files."""
    work = repo.parent / "state" / "worktrees" / "W-01"
    open_worktree(repo, work, "factory/W-01", "main")
    for name, text in files.items():
        (work / name).write_text(text, encoding="utf-8")
    git(work, "add", "-A")
    git(work, "commit", "-q", "-m", "W-01: a change")
    return work


def holdout(tmp_path, command: str = "grep -q yes done.txt") -> Path:
    """Tests the implementer never saw: here one line of shell."""
    path = tmp_path / "kit-holdout.sh"
    path.write_text(command + "\n", encoding="utf-8")
    return path


def run(repo: Path, spec: Spec, hidden: Path | None) -> EvidencePacket:
    clean = repo.parent / "state" / "verify" / "W-01"
    return verify(
        "W-01", spec, "abc", repo, clean, "main", "factory/W-01", hidden
    )


def test_a_good_change_passes_every_check_and_the_packet_says_which(tmp_path):
    repo = make_repo(tmp_path)
    change(repo, {"done.txt": "yes\n"})
    packet = run(repo, SPEC, holdout(tmp_path))
    assert [what for what, why in packet.checks] == [
        "evidence: the repository's own check",
        "evidence: it says yes",
        "constraints: all hold",
        "holdout: tests the implementer never saw",
    ]
    assert packet.failed == []
    assert packet.item == "W-01" and packet.spec_sha256 == "abc"
    assert packet.base_commit == git(repo, "rev-parse", "main").strip()
    assert packet.head_commit == git(repo, "rev-parse", "factory/W-01").strip()


def test_verified_is_not_yet_green_a_reviewer_has_to_agree(tmp_path):
    repo = make_repo(tmp_path)
    change(repo, {"done.txt": "yes\n"})
    packet = run(repo, SPEC, holdout(tmp_path))
    assert not packet.failed and packet.review is None
    assert not packet.green
    assert packet.model_copy(update={"review": []}).green
    assert not packet.model_copy(update={"review": ["tests: none"]}).green


def test_the_policy_is_read_from_the_base_branch_not_from_the_change(tmp_path):
    repo = make_repo(tmp_path)
    work = change(repo, {POLICY: LOOSE})
    assert read_policy(work, "HEAD").must_not_touch == []
    policy = read_policy(repo, "main")
    assert policy.must_not_touch == [".factory/*", "check.sh"]
    assert policy.tests_must_not_shrink


def test_a_change_cannot_loosen_the_rules_it_is_checked_by(tmp_path):
    """It removes a test and rewrites the policy so that this is allowed."""
    repo = make_repo(tmp_path)
    change(repo, {"done.txt": "yes\n", POLICY: LOOSE, "tests/test_app.py": ""})
    packet = run(repo, ANYWHERE, holdout(tmp_path))
    assert f"constraint: must_not_touch: {POLICY} was changed" in packet.failed
    removed = "constraint: tests_must_not_shrink: test_one was removed"
    assert removed in packet.failed
    hidden = packet.checks[-1]
    assert hidden == ("holdout: tests the implementer never saw", "")


def test_a_change_cannot_rewrite_the_check_script_either(tmp_path):
    repo = make_repo(tmp_path)
    change(repo, {"done.txt": "no\n", "check.sh": "echo check: OK\n#\n"})
    packet = run(repo, ANYWHERE, None)
    assert "constraint: must_not_touch: check.sh was changed" in packet.failed


def test_a_file_outside_the_specs_list_fails_the_change(tmp_path):
    repo = make_repo(tmp_path)
    change(repo, {"done.txt": "yes\n", "extra.py": "x = 1\n"})
    packet = run(repo, SPEC, holdout(tmp_path))
    assert packet.failed == [
        "constraint: only_touch: extra.py is not an allowed path"
    ]


def test_the_checks_run_in_a_clean_checkout_not_where_the_work_was_done(
    tmp_path,
):
    """What the implementer left lying about and never committed is gone."""
    repo = make_repo(tmp_path)
    work = change(repo, {"notes.txt": "nothing yet\n"})
    (work / "done.txt").write_text("yes\n", encoding="utf-8")
    (work / "debug.log").write_text("yes\n", encoding="utf-8")
    packet = run(repo, ANYWHERE, None)
    clean = tmp_path / "state" / "verify" / "W-01"
    assert not (clean / "done.txt").exists()
    assert not (clean / "debug.log").exists()
    assert packet.failed[0].startswith("evidence: it says yes: exit code")


def test_the_checkout_holds_the_commit_and_compares_it_with_the_base(tmp_path):
    repo = make_repo(tmp_path)
    change(repo, {"done.txt": "yes\n"})
    clean = tmp_path / "state" / "verify" / "W-01"
    checkout(repo, clean, "factory/W-01", "main")
    assert changed_lines(clean) == {"done.txt": 1}
    checkout(repo, clean, "factory/W-01", "main")  # again: a new folder
    assert (clean / "done.txt").read_text(encoding="utf-8") == "yes\n"
    assert git(repo, "status", "--porcelain") == ""
    assert git(repo, "rev-parse", "--abbrev-ref", "HEAD").strip() == "main"


def test_the_holdout_is_copied_in_late_and_is_no_part_of_the_change(tmp_path):
    repo = make_repo(tmp_path)
    change(repo, {"done.txt": "yes\n"})
    packet = run(repo, SPEC, holdout(tmp_path))
    clean = tmp_path / "state" / "verify" / "W-01"
    assert (clean / "tests" / "test_holdout.py").is_file()
    assert ("constraints: all hold", "") in packet.checks
    work = tmp_path / "state" / "worktrees" / "W-01"
    assert not (work / "tests" / "test_holdout.py").exists()
    assert not (repo / "tests" / "test_holdout.py").exists()


def test_a_change_whose_own_evidence_passes_can_fail_the_holdout(tmp_path):
    repo = make_repo(tmp_path)
    change(repo, {"done.txt": "yes, more or less\n"})
    packet = run(repo, SPEC, holdout(tmp_path, "grep -qx yes done.txt"))
    assert len(packet.failed) == 1
    assert packet.failed[0].startswith(
        "holdout: tests the implementer never saw: exit code 1, expected 0"
    )


def test_without_a_holdout_a_change_is_not_verified(tmp_path):
    repo = make_repo(tmp_path)
    change(repo, {"done.txt": "yes\n"})
    packet = run(repo, SPEC, None)
    hidden = "holdout: tests the implementer never saw"
    assert packet.failed == [f"{hidden}: no holdout tests exist for this item"]


def test_the_policys_own_checks_run_before_the_specs(tmp_path):
    repo = make_repo(tmp_path)
    change(repo, {"done.txt": "yes\n"})
    policy = RepoPolicy(checks=[Check(name="never", command="false")])
    clean = tmp_path / "state" / "verify" / "W-01"
    checkout(repo, clean, "factory/W-01", "main")
    first = run_checks(SPEC, policy, clean, None)[0]
    assert first[0] == "evidence: never" and first[1].startswith("exit code 1")


def test_neither_the_spec_nor_the_policy_loosens_the_other():
    spec = SPEC.model_copy(
        update={"constraints": Constraints(must_not_touch=["data/*"])}
    )
    policy = RepoPolicy(must_not_touch=["scripts/*"])
    both = limits(spec, policy)
    assert both.must_not_touch == ["data/*", "scripts/*"]
    assert both.tests_must_not_shrink  # the policy asks, the spec did not
    strict = SPEC.constraints.model_copy(
        update={"tests_must_not_shrink": True}
    )
    spec = SPEC.model_copy(update={"constraints": strict})
    both = limits(spec, RepoPolicy(tests_must_not_shrink=False))
    assert both.tests_must_not_shrink  # the spec asks, the policy did not
    assert both.only_touch == ["done.txt"] and both.max_changed_lines == 5


def test_a_policy_is_a_closed_shape_and_main_must_have_one(tmp_path):
    with pytest.raises(ValidationError):
        RepoPolicy.model_validate({"must_not_tuoch": []})
    assert RepoPolicy().tests_must_not_shrink
    repo = tmp_path / "bare"
    repo.mkdir()
    (repo / "a.txt").write_text("a\n", encoding="utf-8")
    snapshot(repo)
    with pytest.raises(ValueError, match="git show failed"):
        read_policy(repo, "main")
