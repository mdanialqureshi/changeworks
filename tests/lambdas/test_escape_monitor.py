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
