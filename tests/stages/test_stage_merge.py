"""Route and merge: facts from the table and GitHub, never the event."""

from __future__ import annotations

import pytest
from stagekit import (
    BASE,
    HEAD,
    ITEM,
    NEW_BASE,
    NOW,
    OTHER_HEAD,
    OTHER_TREE,
    PK,
    REPO_ID,
    FakeGitHub,
    approve_review,
    open_pr,
    seed_autonomy,
    seed_gate2,
    seed_published,
)

from changeworks.github.client import HeadMoved, MergeBlocked, PullReview
from changeworks.stages import MERGE, META, merge_history_sk, repo_pk
from changeworks.stages.merge import merge, route
from changeworks.state.table import Table

ALLOW = {"maintainer"}
DOCS = ["docs/usage.md", "README.md"]


def setup(
    task_class: str = "bug",
    paths: list[str] | None = None,
    *,
    risk: str = "medium",
    earned: list[str] | None = None,
) -> tuple[Table, FakeGitHub]:
    table = Table()
    seed_published(table, task_class=task_class, risk=risk, paths=paths)
    if earned is not None:
        seed_autonomy(table, earned)
    gh = FakeGitHub()
    open_pr(gh)
    return table, gh


def do_route(table, gh, item=ITEM, reviewers=ALLOW):
    return route(item, table, gh, reviewers=reviewers, now=NOW)


def do_merge(table, gh, item=ITEM, allowlist=ALLOW):
    return merge(item, table, gh, allowlist=allowlist, now=NOW)


# --- route -------------------------------------------------------------


def test_bug_goes_to_gate2_with_a_review_request() -> None:
    table, gh = setup()
    assert do_route(table, gh) == {"outcome": "gate2"}
    assert ("mark_ready_for_review", ("PR_node12",)) in gh.calls
    assert ("request_review", (12, ("maintainer",))) in gh.calls
    assert "merge_pull" not in gh.names()


def test_earned_docs_item_auto_merges() -> None:
    table, gh = setup("docs", DOCS, risk="low", earned=["docs"])
    assert do_route(table, gh) == {"outcome": "auto"}
    assert "request_review" not in gh.names()
    assert do_merge(table, gh) == {"outcome": "merged", "pr": 12}
    stored = table.get(PK, MERGE)
    assert stored["auto"] is True and stored["approved_by"] is None


@pytest.mark.parametrize("earned", [None, []])
def test_docs_item_without_earned_autonomy_waits_for_gate2(earned) -> None:
    table, gh = setup("docs", DOCS, risk="low", earned=earned)
    assert do_route(table, gh) == {"outcome": "gate2"}
    assert do_merge(table, gh) == {
        "outcome": "needs_human",
        "reason": "no_valid_approval",
    }
    assert "merge_pull" not in gh.names()


def test_unreadable_autonomy_record_is_supervised() -> None:
    table, gh = setup("docs", DOCS, risk="low")
    table.put({"pk": repo_pk(REPO_ID), "sk": "AUTONOMY", "auto_merge": 1})
    assert do_route(table, gh) == {"outcome": "gate2"}


def test_docs_item_touching_code_waits_for_gate2() -> None:
    table, gh = setup("docs", ["docs/a.md", "docs/conf.py"], earned=["docs"])
    assert do_route(table, gh) == {"outcome": "gate2"}


def test_test_item_always_waits_even_in_an_earned_repo() -> None:
    table, gh = setup("test", ["tests/test_a.py"], earned=["docs", "test"])
    assert do_route(table, gh) == {"outcome": "gate2"}


def test_event_class_and_autonomy_are_never_trusted() -> None:
    table, gh = setup("bug", DOCS, earned=["docs"])
    forged = {**ITEM, "class": "docs", "auto_merge": ["docs"], "risk": "low"}
    assert do_route(table, gh, item=forged) == {"outcome": "gate2"}
    assert do_merge(table, gh, item=forged) == {
        "outcome": "needs_human",
        "reason": "no_valid_approval",
    }
    assert "merge_pull" not in gh.names()


def test_route_base_moved_head_moved_tree_changed() -> None:
    table, gh = setup()
    gh.branches["main"] = NEW_BASE
    assert do_route(table, gh) == {"outcome": "base_moved"}
    assert "request_review" not in gh.names()
    table, gh = setup()
    open_pr(gh, head=OTHER_HEAD)
    gh.trees[OTHER_HEAD] = OTHER_TREE
    assert do_route(table, gh) == {
        "outcome": "needs_human",
        "reason": "tree_mismatch",
    }
    table, gh = setup()
    gh.trees[HEAD] = OTHER_TREE
    assert do_route(table, gh)["reason"] == "tree_mismatch"


# --- merge -------------------------------------------------------------


def approved(task_class: str = "bug", **kwargs) -> tuple[Table, FakeGitHub]:
    table, gh = setup(task_class, **kwargs)
    seed_gate2(table)
    gh.reviews = [approve_review()]
    return table, gh


def test_gate2_approved_merges_the_verified_head() -> None:
    table, gh = approved()
    assert do_merge(table, gh) == {"outcome": "merged", "pr": 12}
    assert ("merge_pull", (12, HEAD)) in gh.calls
    assert ("mark_ready_for_review", ("PR_node12",)) in gh.calls
    stored = table.get(PK, MERGE)
    assert stored["approved_by"] == "maintainer" and stored["auto"] is False
    history = table.get(repo_pk(REPO_ID), merge_history_sk(12))
    assert history["class"] == "bug" and history["human_edited"] is False
    assert table.get(PK, META)["status"] == "done"


def test_approval_login_matches_case_insensitively() -> None:
    table, gh = setup()
    seed_gate2(table, login="Maintainer")
    gh.reviews = [approve_review("MAINTAINER")]
    gh.permissions["Maintainer"] = "admin"
    assert do_merge(table, gh)["outcome"] == "merged"


@pytest.mark.parametrize(
    "spoil",
    [
        "changes_requested_later",
        "not_allowlisted",
        "permission_revoked",
        "stale_commit",
        "no_review_on_github",
        "dismissed",
    ],
)
def test_an_approval_that_no_longer_holds_never_merges(spoil) -> None:
    table, gh = approved()
    if spoil == "changes_requested_later":
        gh.reviews.append(
            PullReview(2, "maintainer", "CHANGES_REQUESTED", HEAD, NOW)
        )
    elif spoil == "not_allowlisted":
        seed_gate2(table, login="stranger")
        gh.reviews = [approve_review("stranger")]
        gh.permissions["stranger"] = "admin"
    elif spoil == "permission_revoked":
        gh.permissions["maintainer"] = "read"
    elif spoil == "stale_commit":
        seed_gate2(table, commit=OTHER_HEAD)
        gh.reviews = [approve_review(commit=OTHER_HEAD)]
    elif spoil == "no_review_on_github":
        gh.reviews = []
    elif spoil == "dismissed":
        gh.reviews.append(PullReview(3, "maintainer", "DISMISSED", HEAD, NOW))
    assert do_merge(table, gh) == {
        "outcome": "needs_human",
        "reason": "no_valid_approval",
    }
    assert "merge_pull" not in gh.names()


def test_a_comment_after_approval_does_not_undo_it() -> None:
    table, gh = approved()
    gh.reviews.append(PullReview(4, "maintainer", "COMMENTED", HEAD, NOW))
    assert do_merge(table, gh)["outcome"] == "merged"


def test_base_moved_never_merges() -> None:
    table, gh = approved()
    gh.branches["main"] = NEW_BASE
    assert do_merge(table, gh) == {"outcome": "base_moved"}
    assert "merge_pull" not in gh.names()


def test_base_moved_on_an_earned_docs_item_never_merges() -> None:
    table, gh = setup("docs", DOCS, risk="low", earned=["docs"])
    gh.branches["main"] = NEW_BASE
    assert do_merge(table, gh) == {"outcome": "base_moved"}
    assert "merge_pull" not in gh.names()


def test_head_moved_is_refused_not_merged() -> None:
    table, gh = approved()
    open_pr(gh, head=OTHER_HEAD)  # a new push with the same tree
    gh.trees[OTHER_HEAD] = gh.trees[HEAD]
    gh.reviews = [approve_review(commit=OTHER_HEAD)]
    seed_gate2(table, commit=OTHER_HEAD)  # approved the new head
    assert do_merge(table, gh) == {
        "outcome": "needs_human",
        "reason": "head_moved",
    }
    assert "merge_pull" not in gh.names()


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (HeadMoved(409, "Head branch was modified."), "head_moved"),
        (MergeBlocked(405, "Base branch was modified."), "base_moved"),
        (MergeBlocked(405, "Head branch is not up to date"), "base_moved"),
        (MergeBlocked(405, "Pull Request is not mergeable"), "merge_blocked"),
        (MergeBlocked(422, "Validation Failed"), "merge_blocked"),
    ],
)
def test_github_merge_refusals_are_typed(error, expected) -> None:
    table, gh = approved()
    gh.merge_error = error
    result = do_merge(table, gh)
    if expected == "base_moved":
        assert result == {"outcome": "base_moved"}
    else:
        assert result == {"outcome": "needs_human", "reason": expected}
    assert table.get(PK, MERGE) is None


def test_autonomy_revoked_after_routing_is_rechecked_at_merge() -> None:
    table, gh = setup("docs", DOCS, risk="low", earned=["docs"])
    assert do_route(table, gh) == {"outcome": "auto"}
    seed_autonomy(table, [])  # an escape revoked it
    assert do_merge(table, gh)["reason"] == "no_valid_approval"
    assert "merge_pull" not in gh.names()


def test_high_risk_closed_pr_and_missing_records_never_merge() -> None:
    table, gh = approved(risk="high")
    assert do_merge(table, gh)["reason"] == "high_risk"
    table, gh = approved()
    gh.pr = gh.pr.__class__(**{**gh.pr.__dict__, "state": "closed"})
    assert do_merge(table, gh)["reason"] == "pr_not_open"
    gh = FakeGitHub()
    assert do_merge(Table(), gh)["reason"] == "no_triage"
    table = Table()
    seed_published(table)
    table.put({**table.get(PK, "PR"), "execution": "W-501-7-9"})
    assert do_merge(table, gh)["reason"] == "no_pr"
    assert "merge_pull" not in gh.names()


def test_merge_results_match_the_state_machine() -> None:
    from changeworks.pipeline.asl import ROLES, definition

    states = definition({role: "arn" for role in ROLES})["States"]
    merged = {c["StringEquals"] for c in states["Merged"]["Choices"]}
    # every merge outcome, plus `paused` from the kill switch
    assert merged == {"merged", "base_moved", "paused"}
    routed = {c["StringEquals"] for c in states["Routed"]["Choices"]}
    assert "auto" in routed
    assert BASE != NEW_BASE
