"""Earned autonomy: docs auto-merge is earned slowly and lost at once."""

from datetime import UTC, datetime, timedelta

import pytest

from changeworks.state.autonomy import (
    Fingerprint,
    Merge,
    RepoAutonomy,
    RevokeReason,
    earn_docs,
    enforce,
    qualifying_docs_merges,
    revocation_reason,
    wilson_upper,
)
from changeworks.state.ledger import Route

REPO = "me/demo"
START = datetime(2026, 1, 1, tzinfo=UTC)
NOW = datetime(2026, 6, 1, tzinfo=UTC)
FP = Fingerprint(
    engine="claude-code",
    model_id="claude-haiku-5-5",
    prompt_hash="abc123",
    billing_route=Route.PLAN,
)


def fresh() -> RepoAutonomy:
    return RepoAutonomy.start(REPO, FP, START)


def merge(
    age: timedelta = timedelta(days=30),
    *,
    item_class: str = "docs",
    approved_by: str | None = "maintainer",
    human_edited: bool = False,
    escape: bool = False,
    repo: str = REPO,
) -> Merge:
    return Merge(
        repo=repo,
        item_class=item_class,
        approved_by=approved_by,
        human_edited=human_edited,
        merged_at=NOW - age,
        escape=escape,
    )


def clean(n: int, age: timedelta = timedelta(days=30)) -> list[Merge]:
    return [merge(age + timedelta(minutes=i)) for i in range(n)]


def test_starts_supervised() -> None:
    state = fresh()
    assert state.auto_merge == []
    assert state.counting_since == START


def test_merge_accepts_class_alias() -> None:
    m = Merge.model_validate(
        {
            "repo": REPO,
            "class": "docs",
            "approved_by": "a",
            "human_edited": False,
            "merged_at": NOW,
            "escape": False,
        }
    )
    assert m.item_class == "docs"


def test_merge_requires_aware_datetime() -> None:
    with pytest.raises(ValueError):
        Merge(
            repo=REPO,
            item_class="docs",
            approved_by="a",
            human_edited=False,
            merged_at=datetime(2026, 1, 1),
        )


# --- earning -----------------------------------------------------------


def test_earns_docs_with_exactly_ten() -> None:
    state = earn_docs(fresh(), clean(10), 0, NOW)
    assert state.auto_merge == ["docs"]
    assert state.earned_at == NOW


def test_nine_is_not_enough() -> None:
    assert earn_docs(fresh(), clean(9), 0, NOW).auto_merge == []


def test_needs_exactly_fourteen_days_of_watch() -> None:
    nine_old = clean(9)
    exactly = merge(timedelta(days=14))
    almost = merge(timedelta(days=14) - timedelta(seconds=1))
    assert earn_docs(fresh(), [*nine_old, almost], 0, NOW).auto_merge == []
    assert earn_docs(fresh(), [*nine_old, exactly], 0, NOW).auto_merge == [
        "docs"
    ]


def test_a_single_human_edit_blocks_earning() -> None:
    merges = [*clean(9), merge(human_edited=True)]
    assert earn_docs(fresh(), merges, 0, NOW).auto_merge == []


def test_a_single_escape_blocks_earning() -> None:
    merges = [*clean(10), merge(escape=True)]
    assert earn_docs(fresh(), merges, 0, NOW).auto_merge == []


def test_an_escape_on_another_class_blocks_earning() -> None:
    merges = [*clean(10), merge(item_class="bug", escape=True)]
    assert earn_docs(fresh(), merges, 0, NOW).auto_merge == []


def test_bench_escape_blocks_earning() -> None:
    assert earn_docs(fresh(), clean(10), 1, NOW).auto_merge == []


def test_missing_bench_evidence_blocks_earning() -> None:
    assert earn_docs(fresh(), clean(10), None, NOW).auto_merge == []


def test_only_supervised_docs_on_this_repo_count() -> None:
    merges = [
        *clean(9),
        merge(approved_by=None),  # auto-merged, not supervised
        merge(item_class="test"),
        merge(repo="me/other"),
    ]
    state = fresh()
    assert len(qualifying_docs_merges(state, merges, NOW)) == 9
    assert earn_docs(state, merges, 0, NOW).auto_merge == []


def test_merges_before_counting_since_do_not_count() -> None:
    old = [
        Merge(
            repo=REPO,
            item_class="docs",
            approved_by="m",
            human_edited=False,
            merged_at=START - timedelta(days=1 + i),
        )
        for i in range(10)
    ]
    assert earn_docs(fresh(), old, 0, NOW).auto_merge == []


def test_earning_twice_is_unchanged() -> None:
    once = earn_docs(fresh(), clean(10), 0, NOW)
    later = NOW + timedelta(days=1)
    assert earn_docs(once, clean(10), 0, later) == once


def test_state_is_immutable() -> None:
    state = fresh()
    with pytest.raises(ValueError):
        state.repo = "x"  # type: ignore[misc]


# --- revocation --------------------------------------------------------


def earned() -> RepoAutonomy:
    state = earn_docs(fresh(), clean(10), 0, NOW)
    assert state.auto_merge == ["docs"]
    return state


@pytest.mark.parametrize(
    ("kwargs", "reason"),
    [
        ({"escape": True}, RevokeReason.ESCAPE),
        ({"readiness": 2}, RevokeReason.READINESS),
        ({"readiness": 1}, RevokeReason.READINESS),
        (
            {"fingerprint": FP.model_copy(update={"engine": "harness"})},
            RevokeReason.ENGINE,
        ),
        (
            {
                "fingerprint": FP.model_copy(
                    update={"model_id": "claude-sonnet-5-5"}
                )
            },
            RevokeReason.MODEL_ID,
        ),
        (
            {"fingerprint": FP.model_copy(update={"prompt_hash": "def456"})},
            RevokeReason.PROMPT_HASH,
        ),
        (
            {
                "fingerprint": FP.model_copy(
                    update={"billing_route": Route.API}
                )
            },
            RevokeReason.BILLING_ROUTE,
        ),
    ],
)
def test_every_revocation_trigger(kwargs: dict, reason: RevokeReason) -> None:
    args = {"fingerprint": FP, "readiness": 3, "escape": False, **kwargs}
    state = earned()
    assert revocation_reason(state, **args) is reason
    later = NOW + timedelta(days=2)
    revoked = enforce(state, now=later, **args)
    assert revoked.auto_merge == []
    assert revoked.revoked_reason is reason
    assert revoked.counting_since == later
    assert revoked.earned_at is None
    assert revoked.fingerprint == args["fingerprint"]


def test_no_trigger_keeps_autonomy() -> None:
    state = earned()
    assert (
        revocation_reason(state, fingerprint=FP, readiness=3, escape=False)
        is None
    )
    kept = enforce(state, fingerprint=FP, readiness=5, escape=False, now=NOW)
    assert kept == state


def test_escape_wins_over_other_reasons() -> None:
    other = FP.model_copy(update={"engine": "harness"})
    reason = revocation_reason(
        earned(), fingerprint=other, readiness=1, escape=True
    )
    assert reason is RevokeReason.ESCAPE


def test_revoke_method_back_to_zero() -> None:
    later = NOW + timedelta(days=1)
    revoked = earned().revoke(RevokeReason.ESCAPE, later)
    assert revoked.auto_merge == []
    assert revoked.fingerprint == FP
    # The old ten no longer count: back to zero.
    assert earn_docs(revoked, clean(10), 0, later).auto_merge == []


def test_must_re_earn_with_ten_new_merges_after_revocation() -> None:
    revoked_at = NOW
    state = earned().revoke(RevokeReason.PROMPT_HASH, revoked_at)
    after = revoked_at + timedelta(days=40)
    new = [
        Merge(
            repo=REPO,
            item_class="docs",
            approved_by="m",
            human_edited=False,
            merged_at=revoked_at + timedelta(days=1, minutes=i),
        )
        for i in range(10)
    ]
    assert earn_docs(state, new, 0, after).auto_merge == ["docs"]


def test_revocation_while_supervised_resets_the_count() -> None:
    state = fresh().revoke(RevokeReason.ESCAPE, NOW - timedelta(days=20))
    # Five merges were before the reset; only the five after count.
    merges = [*clean(5, timedelta(days=25)), *clean(5, timedelta(days=15))]
    assert len(qualifying_docs_merges(state, merges, NOW)) == 5
    assert earn_docs(state, merges, 0, NOW).auto_merge == []


# --- evidence bound ----------------------------------------------------


def test_wilson_upper_bounds() -> None:
    assert wilson_upper(0, 10) == pytest.approx(0.28, abs=0.005)
    assert wilson_upper(0, 14) == pytest.approx(0.22, abs=0.006)
    assert wilson_upper(0, 0) == 1.0
    assert wilson_upper(10, 10) == 1.0
    assert wilson_upper(0, 14) < wilson_upper(0, 10)
