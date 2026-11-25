"""Publish: the tree check comes before the PR and the check run."""

from __future__ import annotations

import pytest
from stagekit import (
    BASE,
    BRANCH,
    HEAD,
    ITEM,
    NEW_BASE,
    NOW,
    OTHER_HEAD,
    OTHER_TREE,
    PK,
    RUN,
    TREE,
    FakeGitHub,
    seed_accepted,
    seed_verified,
)

from changeworks.stages import META, PR, attempt_sk, publish_sk, verify_sk
from changeworks.stages.publish import publish
from changeworks.state.table import Table


@pytest.fixture
def table() -> Table:
    t = Table()
    seed_accepted(t)
    seed_verified(t)
    return t


@pytest.fixture
def gh() -> FakeGitHub:
    return FakeGitHub()


def run(table, gh, round_=0, attempt=1):
    return publish(ITEM, round_, attempt, table, gh, now=NOW)


def test_push_tree_check_pr_then_check_run(table, gh) -> None:
    result = run(table, gh)
    assert result == {"outcome": "ok", "pr": 12}
    names = gh.names()
    assert names.index("push_patch") < names.index("create_draft_pr")
    assert names.index("create_draft_pr") < names.index("create_check_run")
    push = next(args for name, args in gh.calls if name == "push_patch")
    assert push == (BASE, BRANCH)  # verify's base, the execution's branch
    assert gh.check_runs == [(HEAD, "success")]
    check = next(a for n, a in gh.calls if n == "create_check_run")
    assert check[1] == "changeworks/verify"
    pr = table.get(PK, PR)
    assert (pr["number"], pr["head_sha"], pr["verified_tree"]) == (
        12,
        HEAD,
        TREE,
    )
    assert pr["verified_base_sha"] == BASE
    assert pr["changed_paths"] == ["src/quill/invoice.py"]
    assert table.get(RUN, publish_sk(1, 0))["outcome"] == "ok"
    assert table.get(PK, META)["status"] == "pr-open"
    assert "factory:pr-open" in gh.labels


def test_tree_mismatch_refuses_and_posts_no_pr_or_check_run(table, gh) -> None:
    gh.push_tree = OTHER_TREE
    result = run(table, gh)
    assert result == {"outcome": "needs_human", "reason": "tree_mismatch"}
    assert "create_draft_pr" not in gh.names()
    assert "create_check_run" not in gh.names()
    assert gh.check_runs == []
    stored = table.get(RUN, publish_sk(1, 0))
    assert (stored["verified_tree"], stored["pushed_tree"]) == (
        TREE,
        OTHER_TREE,
    )
    assert table.get(PK, PR) is None
    assert table.get(PK, META)["status"] == "triaged"


def test_malformed_pushed_tree_is_a_mismatch_too(table, gh) -> None:
    gh.push_tree = "not-a-sha"
    assert run(table, gh)["reason"] == "tree_mismatch"
    assert gh.check_runs == []


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"outcome": "fail"}, "not_verified"),
        ({"spec_hash": "f" * 64}, "spec_mismatch"),
        ({"tree": ""}, "missing_evidence"),
        ({"base": ""}, "missing_evidence"),
    ],
)
def test_inputs_must_agree_or_nothing_is_pushed(gh, change, reason) -> None:
    table = Table()
    seed_accepted(table)
    seed_verified(table, **change)
    assert run(table, gh) == {"outcome": "needs_human", "reason": reason}
    assert "push_patch" not in gh.names()


def test_missing_gate1_approval_is_a_spec_mismatch(table, gh) -> None:
    table.put({"pk": PK, "sk": "APPROVAL#gate1", "login": "x"})
    assert run(table, gh)["reason"] == "spec_mismatch"
    assert "push_patch" not in gh.names()


def test_missing_attempt_or_spec(gh) -> None:
    table = Table()
    seed_accepted(table)
    assert run(table, gh)["reason"] == "no_spec"
    seed_verified(table)
    assert run(table, gh, attempt=2)["reason"] == "spec_mismatch"


def test_protected_path_in_the_patch_is_refused(gh) -> None:
    patch = (
        "diff --git a/.github/workflows/ci.yml b/.github/workflows/ci.yml\n"
        "index 1..2 100644\n--- a/.github/workflows/ci.yml\n"
        "+++ b/.github/workflows/ci.yml\n@@ -1 +1 @@\n-a\n+b\n"
    )
    table = Table()
    seed_accepted(table)
    seed_verified(table, patch=patch)
    assert run(table, gh)["reason"] == "protected_path"
    assert "push_patch" not in gh.names()


def test_high_risk_and_unparseable_patch(gh) -> None:
    table = Table()
    seed_accepted(table, risk="high")
    seed_verified(table)
    assert run(table, gh)["reason"] == "high_risk"
    table = Table()
    seed_accepted(table)
    seed_verified(table, patch="this is not a diff\n")
    assert run(table, gh)["reason"] == "patch"
    assert "push_patch" not in gh.names()


def test_no_triage_for_this_execution(gh) -> None:
    table = Table()
    seed_accepted(table, execution="W-501-7-3")
    seed_verified(table)
    assert run(table, gh)["reason"] == "no_triage"


def test_republish_after_reverify_reuses_the_pr_with_a_new_check_run(
    table, gh
) -> None:
    assert run(table, gh)["outcome"] == "ok"
    table.put(
        {
            "pk": RUN,
            "sk": verify_sk(1, 1),
            "outcome": "pass",
            "tree": OTHER_TREE,
            "base_sha": NEW_BASE,
        }
    )
    gh.push_head, gh.push_tree = OTHER_HEAD, OTHER_TREE
    assert run(table, gh, round_=1) == {"outcome": "ok", "pr": 12}
    assert gh.names().count("create_draft_pr") == 1
    assert "update_pr_body" in gh.names()
    assert gh.check_runs == [(HEAD, "success"), (OTHER_HEAD, "success")]
    pr = table.get(PK, PR)
    assert (pr["head_sha"], pr["verified_base_sha"]) == (OTHER_HEAD, NEW_BASE)
    assert pr["round"] == 1


def test_evidence_packet_is_escaped_and_mentions_nobody(table, gh) -> None:
    verify = table.get(RUN, verify_sk(1, 0))
    verify["checks"] = [{"name": "@team | x", "ok": True}]
    table.put(verify)
    run(table, gh)
    body = gh.pr_body
    assert "Closes #7" in body
    assert f"`{TREE}` (pushed tree matches)" in body
    assert "3/3 passed" in body and "120 → 121" in body
    assert "&#64;team \\| x: pass" in body
    assert "@" not in body
    assert "`maintainer`" in body


def test_result_carries_keys_only(table, gh) -> None:
    result = run(table, gh)
    assert set(result) <= {"outcome", "pr", "reason"}
    assert table.get(RUN, attempt_sk(1))["patch"]  # the patch stays put
