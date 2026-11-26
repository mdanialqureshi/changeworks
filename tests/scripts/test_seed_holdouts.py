"""scripts/seed_holdouts.py: a holdout set into HOLDOUT#<repoId>."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import boto3
import pytest
from moto import mock_aws

from changeworks.jobs import VerifyPayload
from changeworks.state.dynamo import DynamoTable
from changeworks.state.table import Table
from changeworks.untrusted import spec_hash

SHA = "a" * 40
NOW = datetime(2026, 11, 25, 10, 0, tzinfo=UTC)

TEST_A = """\
import pytest


def test_one():
    assert True


async def test_async():
    pass


def helper():
    pass


class TestThing:
    def test_inner(self):
        pass

    def not_a_test(self):
        pass


class Other:
    def test_ignored(self):
        pass
"""


@pytest.fixture
def holdout(tmp_path: Path) -> Path:
    root = tmp_path / "holdout"
    (root / "sub").mkdir(parents=True)
    (root / "test_a.py").write_text(TEST_A)
    (root / "sub" / "b_test.py").write_text("def test_b():\n    pass\n")
    (root / "conftest.py").write_text("def test_not_collected():\n    pass\n")
    (root / "notes.txt").write_text("not python")
    (root / "__pycache__").mkdir()
    (root / "__pycache__" / "x.py").write_text("def test_cache(): pass\n")
    return root


def test_ids_are_collected_statically(seed_holdouts, holdout):
    held = seed_holdouts.build_set(holdout)
    assert sorted(held.tests) == ["conftest.py", "sub/b_test.py", "test_a.py"]
    assert held.ids == (
        "sub/b_test.py::test_b",
        "test_a.py::test_one",
        "test_a.py::test_async",
        "test_a.py::TestThing::test_inner",
    )


def test_the_set_is_what_holdout_fetch_serves(seed_holdouts, holdout):
    table = Table()
    seed_holdouts.seed(table, holdout, 501, SHA, now=lambda: NOW)
    exact = table.get("HOLDOUT#501", f"SET#{SHA}")
    latest = table.get("HOLDOUT#501", "SET#LATEST")
    assert exact is not None and latest is not None
    assert {k: v for k, v in exact.items() if k != "sk"} == {
        k: v for k, v in latest.items() if k != "sk"
    }
    assert exact["seeded_at"] == "2026-11-25T10:00:00Z"
    # the payload model holdout-fetch builds accepts every path and ID
    VerifyPayload(
        item="W-501-7-1",
        task_class="bug",
        spec="s",
        spec_sha256=spec_hash("s"),
        base_sha=SHA,
        patch="p",
        holdouts=exact["tests"],
        holdout_ids=tuple(exact["ids"]),
    )


def test_ids_can_be_given_but_must_name_a_file(seed_holdouts, holdout):
    held = seed_holdouts.build_set(holdout, ["test_a.py::test_one", " "])
    assert held.ids == ("test_a.py::test_one",)
    with pytest.raises(seed_holdouts.HoldoutError, match="no file"):
        seed_holdouts.build_set(holdout, ["missing.py::test_x"])


@pytest.mark.parametrize(
    "rel", ["/abs.py", "a/../b.py", "a//b.py", "./a.py", "a\\b.py", "a.txt"]
)
def test_unsafe_paths_are_refused(seed_holdouts, rel):
    with pytest.raises(seed_holdouts.HoldoutError, match="unsafe"):
        seed_holdouts.safe_path(rel)


def test_empty_unparsable_or_oversized_sets_are_refused(
    seed_holdouts, tmp_path: Path
):
    root = tmp_path / "h"
    root.mkdir()
    with pytest.raises(seed_holdouts.HoldoutError, match="no \\*.py"):
        seed_holdouts.build_set(root)
    (root / "helper.py").write_text("X = 1\n")
    with pytest.raises(seed_holdouts.HoldoutError, match="no test IDs"):
        seed_holdouts.build_set(root)
    (root / "test_bad.py").write_text("def test_(:\n")
    with pytest.raises(seed_holdouts.HoldoutError, match="parse"):
        seed_holdouts.build_set(root)
    (root / "test_bad.py").write_text(
        "def test_big():\n    pass\n" + "#" * 400_000 + "\n"
    )
    with pytest.raises(seed_holdouts.HoldoutError, match="limit"):
        seed_holdouts.build_set(root)
    with pytest.raises(seed_holdouts.HoldoutError):
        seed_holdouts.build_set(tmp_path / "missing")


def test_bad_keys_are_refused(seed_holdouts, holdout):
    held = seed_holdouts.build_set(holdout)
    with pytest.raises(seed_holdouts.HoldoutError, match="40"):
        seed_holdouts.items(held, 501, "HEAD", NOW)
    with pytest.raises(seed_holdouts.HoldoutError, match="positive"):
        seed_holdouts.items(held, 0, SHA, NOW)


@pytest.fixture
def dynamo(monkeypatch: pytest.MonkeyPatch) -> Iterator[DynamoTable]:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    with mock_aws():
        client = boto3.client("dynamodb", region_name="us-east-1")
        client.create_table(
            TableName="changeworks",
            KeySchema=[
                {"AttributeName": "pk", "KeyType": "HASH"},
                {"AttributeName": "sk", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "pk", "AttributeType": "S"},
                {"AttributeName": "sk", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        yield DynamoTable("changeworks", client)


def test_main_writes_dynamo_and_never_prints_test_text(
    seed_holdouts, holdout, dynamo, capsys
):
    names: list[str] = []

    def table(name: str) -> Any:
        names.append(name)
        return dynamo

    argv = ["--dir", str(holdout), "--repo-id", "501", "--sha", SHA]
    assert seed_holdouts.main(argv, table) == 0
    assert names == ["changeworks"]
    item = dynamo.get("HOLDOUT#501", "SET#LATEST")
    assert item is not None and len(item["ids"]) == 4
    out = capsys.readouterr().out
    assert "4 ID(s)" in out and "test_a.py::TestThing::test_inner" in out
    assert "assert True" not in out


def test_dry_run_writes_nothing(seed_holdouts, holdout, capsys):
    def table(name: str) -> Any:
        raise AssertionError("no table on a dry run")

    argv = ["--dir", str(holdout), "--repo-id", "5", "--sha", SHA, "--dry-run"]
    assert seed_holdouts.main(argv, table) == 0
    assert "would write" in capsys.readouterr().out


def test_main_reports_a_refusal(seed_holdouts, holdout, capsys):
    argv = ["--dir", str(holdout), "--repo-id", "5", "--sha", "nope"]
    assert seed_holdouts.main(argv, lambda name: Table()) == 1
    assert "seed_holdouts:" in capsys.readouterr().err
