"""Shared stage pieces: event keys, the key table, the GitHub protocol."""

from __future__ import annotations

import inspect

import pytest
from stagekit import EXECUTION, ITEM, FakeGitHub

from changeworks.github.client import GitHubClient
from changeworks.stages import (
    GitHub,
    ItemRef,
    approval_sk,
    attempt_sk,
    item_pk,
    merge_history_sk,
    outcome,
    publish_sk,
    ready_pk,
    repo_pk,
    review_sk,
    run_pk,
    token_sk,
    verify_sk,
)


def test_item_ref_reads_keys_and_ignores_everything_else() -> None:
    ref = ItemRef.from_event(
        {**ITEM, "class": "docs", "auto_merge": ["docs"], "risk": "low"}
    )
    assert (ref.repo_id, ref.issue, ref.n) == (501, 7, 1)
    assert ref.pk == "ITEM#501#7"
    assert ref.run == "RUN#W-501-7-1"
    assert ref.branch == "changeworks/issue-7-1"
    assert not hasattr(ref, "auto_merge")
    assert "class" not in ref.model_dump()


@pytest.mark.parametrize(
    "execution",
    ["W-501-8-1", "W-502-7-1", "W-501-7-0", "X-501-7-1", "W-501-7-1 "],
)
def test_item_ref_refuses_an_execution_for_another_item(
    execution: str,
) -> None:
    with pytest.raises(ValueError):
        ItemRef.from_event({**ITEM, "execution": execution})


def test_item_ref_refuses_bad_numbers() -> None:
    with pytest.raises(ValueError):
        ItemRef.from_event({**ITEM, "issue": 0})
    with pytest.raises(ValueError):
        ItemRef.from_event({"repo_id": 501, "issue": 7})


def test_key_layout() -> None:
    assert item_pk(501, 7) == "ITEM#501#7"
    assert run_pk(EXECUTION) == "RUN#W-501-7-1"
    assert repo_pk(501) == "REPO#501"
    assert ready_pk(501) == "READY#501"
    assert token_sk("gate1") == "TOKEN#gate1"
    assert approval_sk("gate2") == "APPROVAL#gate2"
    assert attempt_sk(2) == "ATTEMPT#2"
    assert verify_sk(2, 0) == "VERIFY#2#0"
    assert review_sk(1, 2) == "REVIEW#1#2"
    assert publish_sk(1, 1) == "PUBLISH#1#1"
    assert merge_history_sk(12) == "MERGE#00000012"
    with pytest.raises(ValueError):
        attempt_sk(0)
    with pytest.raises(ValueError):
        verify_sk(1, -1)
    with pytest.raises(ValueError):
        attempt_sk(True)  # type: ignore[arg-type]


def test_outcome_drops_none_keys() -> None:
    assert outcome("ok", pr=12, reason=None) == {"outcome": "ok", "pr": 12}


def test_key_table_is_documented() -> None:
    from changeworks import stages

    doc = stages.__doc__ or ""
    for key in (
        "``META``",
        "``SPEC``",
        "``TOKEN#<gate>``",
        "``COUNTER``",
        "``ATTEMPT#<n>``",
        "``VERIFY#<n>#<round>``",
        "``REPO#<repoId>``",
        "``AUTONOMY``",
        "``READY#<repoId>``",
        "``HOLDOUT#<repoId>``",
        "``DELIVERY#<deliveryId>``",
    ):
        assert key in doc, key


def _members(cls: type) -> set[str]:
    return {
        name
        for name, _ in inspect.getmembers(cls, inspect.isfunction)
        if not name.startswith("_")
    }


def test_real_client_and_fake_provide_the_whole_protocol() -> None:
    wanted = {
        name
        for name in GitHub.__dict__
        if not name.startswith("_") and callable(GitHub.__dict__[name])
    }
    assert wanted <= _members(GitHubClient)
    assert wanted <= _members(FakeGitHub)
    for name in wanted:
        real = inspect.signature(getattr(GitHubClient, name))
        proto = inspect.signature(getattr(GitHub, name))
        assert list(real.parameters) == list(proto.parameters), name
