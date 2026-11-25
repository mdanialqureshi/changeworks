"""The gate Lambda: store the token, ask once, resume on an early answer."""

from __future__ import annotations

from typing import Any

import pytest
from lambdakit import TOKEN, FakeSfn, params

from changeworks.lambdas import gate
from changeworks.stages import (
    PR,
    SPEC,
    TRIAGE,
    StageError,
    approval_sk,
    token_sk,
)
from changeworks.state.table import Table, TableLike
from tests.stages.stagekit import (
    EXECUTION,
    HEAD,
    ITEM,
    NOW,
    PK,
    RUN,
    SPEC_HASH,
    FakeGitHub,
    seed_published,
)


def event(stage: str, **extra: Any) -> dict[str, Any]:
    return {
        "stage": stage,
        "item": dict(ITEM, installation=99),
        "round": 0,
        "attempt": 1,
        "asked": 0,
        "drafts": 0,
        "task_token": TOKEN,
        **extra,
    }


def run(table: TableLike, ev: dict[str, Any], gh=None, sfn=None, p=None):
    gh = gh or FakeGitHub()
    sfn = sfn or FakeSfn()
    result = gate.run(
        ev,
        table=table,
        gh=lambda: gh,
        sfn=sfn,
        params=p or params(),
        now=lambda: NOW,
    )
    return result, gh, sfn


def test_gate1_stores_the_token_and_waits(any_table: TableLike) -> None:
    result, _, sfn = run(any_table, event("gate1"))
    assert result == {"gate": "gate1", "waiting": True}
    held = any_table.get(PK, token_sk("gate1"))
    assert held["token"] == TOKEN
    assert held["execution"] == EXECUTION
    assert len(held["token_sha256"]) == 64
    assert sfn.success == []
    assert TOKEN not in str(result)


def test_needs_info_posts_the_questions_once() -> None:
    table = Table()
    table.put(
        {
            "pk": PK,
            "sk": TRIAGE,
            "execution": EXECUTION,
            "questions": ["Which version?", "What OS?"],
        }
    )
    _, gh, _ = run(table, event("needs_info"))
    assert len(gh.posted) == 1
    assert "1. Which version?" in gh.posted[0]
    run(table, event("needs_info"), gh=gh)
    assert len(gh.posted) == 1
    assert table.get(RUN, "ASKED#0")["comment"] == 9001


def test_needs_info_without_questions_is_an_error() -> None:
    table = Table()
    with pytest.raises(StageError):
        run(table, event("needs_info"))


def test_paused_gate_answers_paused_at_once() -> None:
    table = Table()
    result, _, sfn = run(table, event("gate2"), p=params(pause="true"))
    assert result == {"gate": "gate2", "resumed": "paused"}
    assert sfn.success == [(TOKEN, {"outcome": "paused"})]
    assert table.get(PK, token_sk("gate2")) is None


def test_ci_and_gate2_need_this_executions_pr() -> None:
    table = Table()
    for stage in ("ci", "gate2"):
        with pytest.raises(StageError, match="no PR"):
            run(table, event(stage))


def test_an_early_ci_result_resumes_at_once() -> None:
    table = Table()
    seed_published(table)
    table.put({"pk": PK, "sk": gate.ci_sk(HEAD), "outcome": "green"})
    result, _, sfn = run(table, event("ci"))
    assert result == {"gate": "ci", "resumed": "green"}
    assert sfn.success == [(TOKEN, {"outcome": "green"})]
    held = table.get(PK, token_sk("ci"))
    assert "token" not in held
    assert held["answered"] == "green"
    assert held["head_sha"] == HEAD


def test_an_early_gate2_approval_counts_only_for_the_head() -> None:
    table = Table()
    seed_published(table)
    table.put(
        {
            "pk": PK,
            "sk": approval_sk("gate2"),
            "execution": EXECUTION,
            "commit_id": "e" * 40,
        }
    )
    result, _, _sfn = run(table, event("gate2"))
    assert result == {"gate": "gate2", "waiting": True}
    table.put({**table.get(PK, approval_sk("gate2")), "commit_id": HEAD})
    result, _, _ = run(table, event("gate2"))
    assert result == {"gate": "gate2", "resumed": "approved"}


def test_an_early_gate1_approval_needs_the_same_spec_and_issue() -> None:
    table = Table()
    gh = FakeGitHub()
    table.put(
        {
            "pk": PK,
            "sk": SPEC,
            "execution": EXECUTION,
            "spec_hash": SPEC_HASH,
            "issue_digest": gh.issue.digest,
        }
    )
    table.put(
        {
            "pk": PK,
            "sk": approval_sk("gate1"),
            "execution": EXECUTION,
            "spec_hash": SPEC_HASH,
        }
    )
    result, _, _ = run(table, event("gate1"), gh=gh)
    assert result["resumed"] == "approved"
    table.put({**table.get(PK, SPEC), "issue_digest": "0" * 64})
    result, _, _ = run(table, event("gate1"), gh=gh)
    assert result == {"gate": "gate1", "waiting": True}


def test_the_gate_refuses_other_stages_and_no_token() -> None:
    with pytest.raises(ValueError):
        run(Table(), event("implement"))
    with pytest.raises(ValueError):
        run(Table(), event("gate1", task_token=""))


def test_pr_record_is_per_execution() -> None:
    table = Table()
    seed_published(table)
    table.put({**table.get(PK, PR), "execution": "W-501-7-9"})
    with pytest.raises(StageError):
        run(table, event("ci"))
