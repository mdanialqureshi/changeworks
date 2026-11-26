"""The escape monitor: mark escapes, revoke, earn docs (DESIGN §2.3)."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from lambdakit import params, scan

from changeworks.github.client import MergedPull
from changeworks.lambdas import monitor
from changeworks.stages import AUTONOMY, LATEST, ready_pk, repo_pk
from changeworks.state.autonomy import RepoAutonomy
from changeworks.state.table import Table, TableLike
from tests.stages.stagekit import NOW, REPO_ID

START = NOW - timedelta(days=60)


class MergesGitHub:
    def __init__(self, pulls: list[MergedPull]) -> None:
        self.pulls = pulls
        self.keys: list[Any] = []

    def default_branch(self) -> str:
        return "main"

    def list_merged_pulls(self, base: str) -> list[MergedPull]:
        assert base == "main"
        return list(self.pulls)


def install(table: TableLike, level: int = 3) -> None:
    table.put(
        {
            "pk": repo_pk(REPO_ID),
            "sk": "INSTALL",
            "repo": "acme/quillstack",
            "installation": 99,
        }
    )
    table.put({"pk": ready_pk(REPO_ID), "sk": LATEST, "level": level})


def factory_merge(table: TableLike, pr: int, days_ago: int, **extra) -> None:
    table.put(
        {
            "pk": repo_pk(REPO_ID),
            "sk": f"MERGE#{pr:08d}",
            "repo": str(REPO_ID),
            "class": "docs",
            "approved_by": "maintainer",
            "human_edited": False,
            "merged_at": (NOW - timedelta(days=days_ago)).isoformat(),
            "escape": False,
            **extra,
        }
    )


def revert(of: int, days_ago: int, number: int = 900) -> MergedPull:
    return MergedPull(
        number=number,
        title=f"Revert #{of}",
        head_ref="revert",
        merged_at=NOW - timedelta(days=days_ago),
        merge_commit_sha=None,
        reverts=of,
        regression_of=None,
    )


def run(table: TableLike, gh: MergesGitHub, p=None) -> dict[str, Any]:
    def client(keys):
        gh.keys.append(dict(keys))
        return gh

    return monitor.run(
        table=table,
        scan=lambda: scan(table),
        gh=client,
        params=p or params(models={"bench_docs_escapes": 0}),
        now=lambda: NOW,
    )


def seed_state(table: TableLike, auto_merge: list[str], p=None) -> None:
    state = RepoAutonomy(
        repo=str(REPO_ID),
        auto_merge=auto_merge,
        fingerprint=monitor.fingerprint(p or params()),
        counting_since=START,
    )
    table.put(
        {
            "pk": repo_pk(REPO_ID),
            "sk": AUTONOMY,
            **state.model_dump(mode="json"),
        }
    )


def autonomy(table: TableLike) -> RepoAutonomy:
    return RepoAutonomy.model_validate(table.get(repo_pk(REPO_ID), AUTONOMY))


def test_ten_clean_docs_merges_earn_docs(any_table: TableLike) -> None:
    install(any_table)
    seed_state(any_table, [])
    for pr in range(1, 11):
        factory_merge(any_table, pr, days_ago=20)
    gh = MergesGitHub([])
    result = run(any_table, gh)
    assert result["repos"][str(REPO_ID)]["auto_merge"] == ["docs"]
    assert autonomy(any_table).auto_merge == ["docs"]
    assert gh.keys == [
        {"repo_id": REPO_ID, "repo": "acme/quillstack", "installation": 99}
    ]


def test_no_bench_result_or_a_pause_never_earns() -> None:
    for p in (
        params(),
        params(pause="true", models={"bench_docs_escapes": 0}),
    ):
        table = Table()
        install(table)
        seed_state(table, [], p)
        for pr in range(1, 11):
            factory_merge(table, pr, days_ago=20)
        run(table, MergesGitHub([]), p)
        assert autonomy(table).auto_merge == []


def test_a_revert_within_the_watch_is_an_escape_and_revokes() -> None:
    table = Table()
    install(table)
    seed_state(table, ["docs"])
    factory_merge(table, 5, days_ago=10)
    result = run(table, MergesGitHub([revert(5, days_ago=2)]))
    assert result["repos"][str(REPO_ID)]["escapes"] == [5]
    merge = table.get(repo_pk(REPO_ID), "MERGE#00000005")
    assert merge["escape"] is True
    assert merge["escape_pr"] == 900
    state = autonomy(table)
    assert state.auto_merge == []
    assert state.revoked_reason == "escape"
    assert state.counting_since == NOW
    # the next day the same revert is not a new escape
    again = run(table, MergesGitHub([revert(5, days_ago=2)]))
    assert again["repos"][str(REPO_ID)]["escapes"] == []


def test_a_revert_after_the_watch_or_of_another_pr_is_not_an_escape() -> None:
    table = Table()
    install(table)
    seed_state(table, ["docs"])
    factory_merge(table, 5, days_ago=30)
    result = run(
        table, MergesGitHub([revert(5, days_ago=1), revert(77, days_ago=1)])
    )
    assert result["repos"][str(REPO_ID)]["escapes"] == []
    assert autonomy(table).auto_merge == ["docs"]


def test_low_readiness_or_a_new_model_revokes() -> None:
    table = Table()
    install(table, level=2)
    seed_state(table, ["docs"])
    run(table, MergesGitHub([]))
    assert autonomy(table).revoked_reason == "readiness"

    table = Table()
    install(table)
    seed_state(table, ["docs"])
    p = params(models={"default": "claude-other", "bench_docs_escapes": 0})
    run(table, MergesGitHub([]), p)
    state = autonomy(table)
    assert state.revoked_reason == "model_id"
    assert state.fingerprint.model_id == "claude-other"


def test_a_new_repo_starts_supervised() -> None:
    table = Table()
    install(table)
    result = run(table, MergesGitHub([]))
    assert result["repos"][str(REPO_ID)]["auto_merge"] == []
    assert autonomy(table).counting_since == NOW


def test_one_failing_repo_does_not_stop_the_others() -> None:
    table = Table()
    install(table)
    factory_merge(table, 5, days_ago=3)
    table.put(
        {
            "pk": "REPO#502",
            "sk": "INSTALL",
            "repo": "acme/other",
            "installation": 1,
        }
    )

    class Broken(MergesGitHub):
        def list_merged_pulls(self, base: str) -> list[MergedPull]:
            raise RuntimeError("GitHub is down")

    result = run(table, Broken([]))
    assert result["repos"][str(REPO_ID)] == {"error": "RuntimeError"}
    assert result["repos"]["502"]["auto_merge"] == []


def test_the_monitor_reads_repos_by_partition_never_by_scan(any_table) -> None:
    from changeworks.lambdas.ingress import REPOS
    from changeworks.lambdas.monitor import repo_items

    any_table.put({"pk": REPOS, "sk": "7"})
    any_table.put({"pk": "REPO#7", "sk": "INSTALL", "installation": 1})
    any_table.put({"pk": "REPO#7", "sk": "MERGE#12", "class": "docs"})
    any_table.put({"pk": "REPO#8", "sk": "INSTALL"})  # not indexed
    any_table.put({"pk": "HOLDOUT#7", "sk": "SET#LATEST", "tests": "secret"})
    keys = {(i["pk"], i["sk"]) for i in repo_items(any_table)}
    assert keys == {("REPO#7", "INSTALL"), ("REPO#7", "MERGE#12")}


# --- the alarm metrics (§2.7) --------------------------------------------------


def metered(table: TableLike, gh: MergesGitHub, **kwargs) -> tuple[dict, list]:
    sent: list[dict[str, Any]] = []
    result = monitor.run(
        table=table,
        scan=lambda: scan(table),
        gh=lambda keys: gh,
        params=params(models={"bench_docs_escapes": 0}),
        now=lambda: NOW,
        metric=lambda values: sent.append(dict(values)),
        **kwargs,
    )
    return result, sent


def test_losing_earned_docs_sends_autonomy_revoked() -> None:
    table = Table()
    install(table)
    seed_state(table, ["docs"])
    factory_merge(table, 5, days_ago=10)
    result, sent = metered(table, MergesGitHub([revert(5, days_ago=2)]))
    assert result["repos"][str(REPO_ID)]["auto_merge_lost"] is True
    assert sent == [{"AutonomyRevoked": 1}]
    # the next day nothing more is lost, so nothing is sent
    _, sent = metered(table, MergesGitHub([revert(5, days_ago=2)]))
    assert sent == []


def test_a_supervised_repo_restarting_its_count_is_not_a_revocation() -> None:
    # below L3 a supervised repo is "revoked" every day: nothing was earned
    for state in ([], None):
        table = Table()
        install(table, level=2)
        if state is not None:
            seed_state(table, state)
        result, sent = metered(table, MergesGitHub([]))
        assert result["repos"][str(REPO_ID)]["auto_merge_lost"] is False
        assert sent == []


def token(table: TableLike, gate: str, execution: str, days: float, **extra):
    from changeworks.stages import item_pk, token_sk

    repo_id, issue = (int(p) for p in execution.split("-")[1:3])
    table.put(
        {
            "pk": item_pk(repo_id, issue),
            "sk": token_sk(gate),
            "execution": execution,
            "token": "tok",
            "waiting_since": (NOW - timedelta(days=days))
            .isoformat()
            .replace("+00:00", "Z"),
            **extra,
        }
    )


def test_approvals_waiting_more_than_three_days_are_counted() -> None:
    table = Table()
    token(table, "gate1", "W-501-7-1", days=3.5)  # counts
    token(table, "gate2", "W-501-8-2", days=4)  # counts
    token(table, "gate1", "W-501-9-1", days=2.9)  # not yet 3 days
    token(table, "needs_info", "W-501-10-1", days=6)  # not an approval
    token(table, "ci", "W-501-11-1", days=6)  # repo CI, not a person
    token(table, "gate2", "W-501-12-3", days=6)  # an older execution's row
    token(table, "gate1", "W-501-13-1", days=6, token=None)  # answered
    token(table, "gate1", "W-501-14-1", days=6)  # execution not running
    running = [
        "W-501-7-1",
        "W-501-8-2",
        "W-501-9-1",
        "W-501-10-1",
        "W-501-11-1",
        "W-501-12-4",
        "W-501-13-1",
        "not-an-item",
    ]
    result, sent = metered(table, MergesGitHub([]), running=lambda: running)
    assert result["approvals_waiting"] == 2
    assert sent == [{"ApprovalsWaiting": 2}]


def test_no_stale_approval_sends_nothing() -> None:
    table = Table()
    token(table, "gate1", "W-501-7-1", days=1)
    result, sent = metered(
        table, MergesGitHub([]), running=lambda: ["W-501-7-1"]
    )
    assert result["approvals_waiting"] == 0
    assert sent == []


def test_listing_executions_failing_is_reported_not_raised() -> None:
    table = Table()
    install(table)
    seed_state(table, ["docs"])
    factory_merge(table, 5, days_ago=10)

    def broken():
        raise RuntimeError("throttled")

    result, sent = metered(
        table, MergesGitHub([revert(5, days_ago=2)]), running=broken
    )
    assert result["approvals_waiting"] == {"error": "RuntimeError"}
    assert sent == [{"AutonomyRevoked": 1}]


def test_running_executions_pages_through_running_only() -> None:
    calls: list[dict[str, Any]] = []

    class Paginator:
        def paginate(self, **kwargs):
            calls.append(kwargs)
            yield {"executions": [{"name": "W-1-2-1"}]}
            yield {"executions": [{"name": "W-1-3-1"}]}

    class Sfn:
        def get_paginator(self, name: str) -> Paginator:
            assert name == "list_executions"
            return Paginator()

    names = list(monitor.running_executions(Sfn(), "arn:machine"))
    assert names == ["W-1-2-1", "W-1-3-1"]
    assert calls == [
        {"stateMachineArn": "arn:machine", "statusFilter": "RUNNING"}
    ]


def test_the_alarm_metrics_are_known_metrics() -> None:
    from changeworks.lambdas.common import METRICS

    assert {"ApprovalsWaiting", "AutonomyRevoked"} <= set(METRICS)
