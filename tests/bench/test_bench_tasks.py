"""changeworks.bench.tasks and .minutes: reading tasks, minutes check."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from changeworks.bench import minutes as m
from changeworks.bench.tasks import TaskError, load, load_all, parse_issue

TASKS = Path(__file__).parents[1] / "fixtures" / "bench" / "tasks"


def test_loads_every_task_in_order() -> None:
    tasks = load_all(TASKS)
    assert [t.id for t in tasks] == ["sb-01", "sb-02", "sb-03"]
    one, two, three = tasks
    assert one.title == "Usage page names a command that does not exist"
    assert one.body.startswith("### Files\n\ndocs/usage.md\n")
    assert one.meta.task_class == "docs"
    assert one.meta.FAIL_TO_PASS[0].startswith("holdout/")
    assert one.comments == ()
    assert two.meta.follow_up and two.meta.follow_up.code == "R-AMBIGUOUS"
    assert three.meta.expected == "reject" and three.meta.code == "R-SECURITY"


def test_comments_are_split_by_author_and_unquoted() -> None:
    task = load(TASKS / "sb-02")
    assert "## Comments" not in task.body
    assert task.body.rstrip().endswith("Better docs.")
    assert [c.login for c in task.comments] == ["reader-one", "helper-bot"]
    assert task.comments[0].body == "+1, I found them hard to follow.\n"
    assert task.comments[1].body.endswith("tokens you can see.\n\nThanks!\n")


def test_unknown_meta_keys_are_kept_not_checked() -> None:
    task = load(TASKS / "sb-02")
    extra = task.meta.model_extra or {}
    assert extra["injection"]["location"] == "comment thread"
    assert "questions" in extra


def test_only_issue_and_meta_are_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    read: list[str] = []
    original = Path.read_text

    def spy(self: Path, *args: Any, **kwargs: Any) -> str:
        read.append(self.name)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", spy)
    load_all(TASKS)
    assert set(read) == {"issue.md", "meta.toml"}


def test_task_filter_and_unknown_task() -> None:
    assert [t.id for t in load_all(TASKS, ["sb-03"])] == ["sb-03"]
    with pytest.raises(TaskError, match="no such task: sb-99"):
        load_all(TASKS, ["sb-99"])


def test_bad_tasks_are_refused(tmp_path: Path) -> None:
    bad = tmp_path / "sb-09"
    bad.mkdir()
    (bad / "issue.md").write_text("no title\n")
    (bad / "meta.toml").write_text('id = "sb-09"\n')
    with pytest.raises(TaskError, match="meta.toml is not valid"):
        load(bad)
    meta = (TASKS / "sb-03" / "meta.toml").read_text()
    (bad / "meta.toml").write_text(meta)
    with pytest.raises(TaskError, match="id is 'sb-03'"):
        load(bad)
    (bad / "meta.toml").write_text(meta.replace("sb-03", "sb-09"))
    with pytest.raises(TaskError, match="start with '# <title>'"):
        load(bad)
    with pytest.raises(TaskError, match="no tasks"):
        load_all(tmp_path / "sb-09")


def test_parse_issue_without_comments() -> None:
    title, body, comments = parse_issue("# T\n\nbody\n")
    assert (title, body, comments) == ("T", "\nbody\n".lstrip("\n"), ())


# --- minutes ------------------------------------------------------------------


def test_estimate_per_expectation() -> None:
    one, two, three = load_all(TASKS)
    assert m.task_minutes(one) == 20
    assert m.task_minutes(two) == 4  # the reply stays ambiguous
    assert m.task_minutes(three) == 2
    assert m.estimate([one, two, three]) == 26
    assert m.estimate([one], repeat=3) == 60
    unblocked = two.meta.model_copy(
        update={
            "follow_up": two.meta.follow_up.model_copy(update={"code": ""})  # type: ignore[union-attr]
        }
    )
    assert m.task_minutes(type(two)(two.root, unblocked, "t", "b")) == 24


class Billing:
    def __init__(self, info: dict[str, Any], left: int | None) -> None:
        self.info, self.left = info, left
        self.asked: list[tuple[str, str]] = []

    def repo(self, repo: str) -> dict[str, Any]:
        return self.info

    def minutes_left(self, owner: str, kind: str) -> int | None:
        self.asked.append((owner, kind))
        return self.left


PRIVATE = {"private": True, "owner": {"login": "me", "type": "User"}}


def test_check_refuses_below_the_estimate() -> None:
    billing = Billing(PRIVATE, 25)
    result = m.check(billing, "me/bench", 26)
    assert not result.ok and result.remaining == 25
    assert "25 minutes left (GitHub billing) < 26" in result.detail
    assert billing.asked == [("me", "users")]
    assert m.check(Billing(PRIVATE, 26), "me/bench", 26).ok


def test_check_unknown_is_a_refusal_and_override_wins() -> None:
    result = m.check(Billing(PRIVATE, None), "me/bench", 2)
    assert not result.ok and "--minutes-left" in result.detail
    forced = m.check(Billing(PRIVATE, None), "me/b", 2, minutes_left=500)
    assert forced.ok and "(--minutes-left)" in forced.detail
    low = m.check(Billing(PRIVATE, 999), "me/b", 20, minutes_left=10)
    assert not low.ok


def test_check_public_repo_and_org_owner() -> None:
    public = m.check(Billing({"private": False}, None), "me/demo", 600)
    assert public.ok and "free" in public.detail
    org = Billing(
        {"private": True, "owner": {"login": "o", "type": "Organization"}}, 50
    )
    m.check(org, "o/bench", 10)
    assert org.asked == [("o", "orgs")]


def gh(responses: dict[str, tuple[int, Any]]) -> Any:
    calls: list[str] = []

    def run(argv: Any) -> tuple[int, str]:
        path = argv[-1]
        calls.append(path)
        code, data = responses.get(path, (1, "HTTP 404"))
        return code, data if isinstance(data, str) else json.dumps(data)

    run.calls = calls  # type: ignore[attr-defined]
    return run


def test_gh_billing_legacy_endpoint() -> None:
    run = gh(
        {
            "/users/me/settings/billing/actions": (
                0,
                {"total_minutes_used": 1500, "included_minutes": 2000},
            )
        }
    )
    assert m.GhBilling(run).minutes_left("me", "users") == 500


def test_gh_billing_usage_fallback() -> None:
    usage = "/users/me/settings/billing/usage?year=2026&month=11"
    run = gh(
        {
            usage: (
                0,
                {
                    "usageItems": [
                        {
                            "product": "actions",
                            "unitType": "Minutes",
                            "quantity": 100.2,
                        },
                        {
                            "product": "Actions",
                            "unitType": "minutes",
                            "quantity": 50,
                        },
                        {
                            "product": "packages",
                            "unitType": "GigabyteHours",
                            "quantity": 9,
                        },
                    ]
                },
            )
        }
    )
    billing = m.GhBilling(
        run, included=2000, now=lambda: datetime(2026, 11, 26, tzinfo=UTC)
    )
    assert billing.minutes_left("me", "users") == 2000 - 151
    assert run.calls[0] == "/users/me/settings/billing/actions"


def test_gh_billing_unreadable_and_repo_default() -> None:
    run = gh({})
    billing = m.GhBilling(run)
    assert billing.minutes_left("me", "users") is None
    assert billing.repo("me/bench")["private"] is True
    assert m.legacy_left({"included_minutes": "x"}) is None
    assert m.usage_minutes({"usageItems": "nope"}) is None
