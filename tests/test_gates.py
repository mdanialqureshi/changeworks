"""The two human gates, the tree check and the merge decision."""

import hashlib

import pytest

from changeworks.gates import (
    Comment,
    GateResult,
    MergeDecision,
    Reason,
    Review,
    check_change_approval,
    check_spec_approval,
    merge_decision,
    spec8,
    tree_check,
)

SPEC_HASH = hashlib.sha256(b"spec v1").hexdigest()
PREFIX = SPEC_HASH[:8]
ALLOW = ["Alice", "bob"]
SHA_A = "a" * 40
SHA_B = "b" * 40
SHA_C = "c" * 40
TREE = "1" * 40
OTHER_TREE = "2" * 40


def gate1(
    body: str = f"/changeworks approve {PREFIX}",
    *,
    login: str = "alice",
    permission: str = "write",
    spec_hash: str = SPEC_HASH,
    edited: bool = False,
) -> GateResult:
    return check_spec_approval(
        Comment(login=login, body=body),
        allowlist=ALLOW,
        permission=permission,
        spec_hash=spec_hash,
        issue_edited_after_spec=edited,
    )


def gate2(
    *,
    state: str = "approved",
    login: str = "bob",
    permission: str = "maintain",
    commit_id: str = SHA_A,
    evidence: str = SHA_A,
    head: str = SHA_A,
) -> GateResult:
    return check_change_approval(
        Review(login=login, state=state, commit_id=commit_id),
        allowlist=ALLOW,
        permission=permission,
        evidence_head_sha=evidence,
        pr_head_sha=head,
    )


# --- Gate 1 ------------------------------------------------------------


def test_spec8_is_first_eight_hex_of_a_sha256() -> None:
    assert spec8(SPEC_HASH) == PREFIX
    for bad in (SPEC_HASH.upper(), SPEC_HASH[:-1], "abc"):
        with pytest.raises(ValueError):
            spec8(bad)
    with pytest.raises(ValueError):
        spec8("zzzzzzzzzz")


def test_gate1_valid_approval() -> None:
    assert gate1() == GateResult(True, Reason.OK)


def test_gate1_tolerates_surrounding_whitespace() -> None:
    assert gate1(f"  /changeworks approve {PREFIX}\n").ok


@pytest.mark.parametrize("permission", ["write", "maintain", "admin"])
def test_gate1_write_plus_permissions(permission: str) -> None:
    assert gate1(permission=permission).ok


@pytest.mark.parametrize("permission", ["read", "triage", "none", ""])
def test_gate1_refuses_lower_permission(permission: str) -> None:
    assert gate1(permission=permission) == GateResult(False, Reason.PERMISSION)


def test_gate1_wrong_user() -> None:
    assert gate1(login="mallory").reason is Reason.NOT_ALLOWLISTED
    assert gate1(login="").reason is Reason.NOT_ALLOWLISTED


def test_gate1_login_is_case_insensitive() -> None:
    assert gate1(login="ALICE").ok
    assert gate1(login="Bob").ok


def test_gate1_prefix_mismatch() -> None:
    other = hashlib.sha256(b"spec v2").hexdigest()[:8]
    assert other != PREFIX
    result = gate1(f"/changeworks approve {other}")
    assert result == GateResult(False, Reason.HASH_MISMATCH)


def test_gate1_redrafted_spec_invalidates_old_prefix() -> None:
    redraft = hashlib.sha256(b"spec v2").hexdigest()
    assert gate1(spec_hash=redraft).reason is Reason.HASH_MISMATCH


def test_gate1_issue_edited_after_spec() -> None:
    assert gate1(edited=True) == GateResult(False, Reason.ISSUE_EDITED)


@pytest.mark.parametrize(
    "body",
    [
        "",
        "LGTM",
        f"/changeworks approve {PREFIX} please",
        f"please /changeworks approve {PREFIX}",
        f"/changeworks approve {PREFIX.upper()}"
        if PREFIX.upper() != PREFIX
        else "/changeworks approve ABCDEF12",
        f"/changeworks approve {SPEC_HASH[:9]}",
        f"/changeworks approve {SPEC_HASH[:7]}",
        f"/changeworks  approve {PREFIX}",
        f"/Changeworks approve {PREFIX}",
        "/changeworks approve",
        "/changeworks reject " + PREFIX,
    ],
)
def test_gate1_not_a_command(body: str) -> None:
    assert gate1(body).reason is Reason.NOT_A_COMMAND


def test_gate1_wrong_user_checked_before_hash() -> None:
    result = gate1("/changeworks approve 00000000", login="mallory")
    assert result.reason is Reason.NOT_ALLOWLISTED


# --- Gate 2 ------------------------------------------------------------


def test_gate2_valid() -> None:
    assert gate2() == GateResult(True, Reason.OK)
    assert gate2(state="APPROVED").ok
    assert gate2(commit_id=SHA_A.upper()).ok


@pytest.mark.parametrize(
    "state", ["commented", "changes_requested", "dismissed", "pending"]
)
def test_gate2_needs_approved_state(state: str) -> None:
    assert gate2(state=state).reason is Reason.NOT_APPROVED


def test_gate2_wrong_user_and_permission() -> None:
    assert gate2(login="mallory").reason is Reason.NOT_ALLOWLISTED
    assert gate2(permission="read").reason is Reason.PERMISSION


def test_gate2_stale_commit_id() -> None:
    # Approved an earlier push; evidence and PR head are the new commit.
    result = gate2(commit_id=SHA_B, evidence=SHA_A, head=SHA_A)
    assert result == GateResult(False, Reason.STALE_COMMIT)


def test_gate2_head_moved_since_evidence() -> None:
    result = gate2(commit_id=SHA_A, evidence=SHA_A, head=SHA_C)
    assert result == GateResult(False, Reason.HEAD_MOVED)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"commit_id": ""},
        {"commit_id": "abc"},
        {"evidence": "z" * 40},
        {"head": ""},
    ],
)
def test_gate2_malformed_shas_fail_closed(kwargs: dict) -> None:
    assert gate2(**kwargs).reason is Reason.BAD_SHA


def test_gate2_accepts_sha256_object_ids() -> None:
    sha = "d" * 64
    assert gate2(commit_id=sha, evidence=sha, head=sha).ok


# --- tree check --------------------------------------------------------


def test_tree_check_match() -> None:
    assert tree_check(TREE, TREE).ok
    assert tree_check(TREE, TREE.upper()).ok


def test_tree_check_mismatch() -> None:
    assert tree_check(TREE, OTHER_TREE) == GateResult(
        False, Reason.TREE_MISMATCH
    )


def test_tree_check_malformed_fails_closed() -> None:
    assert tree_check("", "").reason is Reason.BAD_SHA
    assert tree_check(TREE, "nope").reason is Reason.BAD_SHA


# --- merge decision ----------------------------------------------------


def decide(**overrides: object) -> MergeDecision:
    args: dict[str, object] = {
        "verified_tree": TREE,
        "pushed_tree": TREE,
        "verified_base_sha": SHA_B,
        "base_sha_now": SHA_B,
        "verified_head_sha": SHA_A,
        "pr_head_sha": SHA_A,
        "item_class": "bug",
        "auto_merge": [],
        "auto_merge_eligible": False,
        "change_approval": None,
    }
    args.update(overrides)
    return merge_decision(**args)  # type: ignore[arg-type]


def test_waits_for_gate2_by_default() -> None:
    assert decide() is MergeDecision.WAIT_GATE2


def test_merges_after_gate2() -> None:
    assert decide(change_approval=GateResult.passed()) is MergeDecision.MERGE


def test_failed_gate2_keeps_waiting() -> None:
    failed = GateResult.failed(Reason.STALE_COMMIT)
    assert decide(change_approval=failed) is MergeDecision.WAIT_GATE2


def test_tree_mismatch_needs_human_even_if_approved() -> None:
    result = decide(
        pushed_tree=OTHER_TREE, change_approval=GateResult.passed()
    )
    assert result is MergeDecision.NEEDS_HUMAN


def test_tree_mismatch_beats_docs_autonomy() -> None:
    result = decide(
        pushed_tree=OTHER_TREE,
        item_class="docs",
        auto_merge=["docs"],
        auto_merge_eligible=True,
    )
    assert result is MergeDecision.NEEDS_HUMAN


def test_base_moved_after_verify_reverifies_never_merges() -> None:
    for overrides in (
        {"change_approval": GateResult.passed()},
        {
            "item_class": "docs",
            "auto_merge": ["docs"],
            "auto_merge_eligible": True,
        },
    ):
        result = decide(base_sha_now=SHA_C, **overrides)
        assert result is MergeDecision.REVERIFY


def test_head_moved_refuses() -> None:
    result = decide(pr_head_sha=SHA_C, change_approval=GateResult.passed())
    assert result is MergeDecision.REFUSE_HEAD_MOVED


def test_head_moved_checked_before_base_moved() -> None:
    result = decide(pr_head_sha=SHA_C, base_sha_now=SHA_C)
    assert result is MergeDecision.REFUSE_HEAD_MOVED


def test_docs_auto_merge_skips_gate2() -> None:
    result = decide(
        item_class="docs", auto_merge=["docs"], auto_merge_eligible=True
    )
    assert result is MergeDecision.MERGE


@pytest.mark.parametrize(
    "overrides",
    [
        {"auto_merge": []},  # repo has not earned it
        {"auto_merge_eligible": False},  # e.g. touches CLAUDE.md
        {"item_class": "test"},  # test always takes Gate 2
        {"item_class": "lint", "auto_merge": ["docs", "lint"]},
    ],
)
def test_docs_path_needs_all_three(overrides: dict) -> None:
    args = {
        "item_class": "docs",
        "auto_merge": ["docs"],
        "auto_merge_eligible": True,
        **overrides,
    }
    assert decide(**args) is MergeDecision.WAIT_GATE2


def test_malformed_head_or_base_fail_closed() -> None:
    assert decide(pr_head_sha="") is MergeDecision.REFUSE_HEAD_MOVED
    assert decide(base_sha_now="nope") is MergeDecision.REVERIFY
