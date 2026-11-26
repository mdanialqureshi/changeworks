"""Actions minutes: refuse a bench pass that would not fit (DESIGN §2.5).

§2.5: "~20 min per item: implement run ~14, verify run with review ~6
... refuses to start a bench pass when the remaining minutes are below
its estimate". Private minutes go only to the frozen bench; public
repos' standard runners are free.

Rules decided here (the design is silent):

- **Estimate per task** (*est.*, each job rounded up to a whole minute):
  an accepted task 20 (§2.5's figure, think runs included); an
  underspecified task 4 (triage, then triage again on
  the reply: two think runs), plus 20 if its follow-up is expected to
  unblock it (no ``code``); a refusal 2 (one triage run). Times the
  number of repeats.
- **Remaining** = included minutes minus minutes used this billing
  month, from GitHub's billing API through ``gh`` (the operator's
  login). The account-level endpoint
  ``/users|orgs/<owner>/settings/billing/actions`` gives both; on the
  enhanced billing platform (where that answers 404 or 410) the usage
  endpoint ``.../settings/billing/usage`` gives minutes used this month
  and the included minutes are ``--included-minutes`` (2,000 on GitHub
  Free). ``--minutes-left N`` replaces the API with the number the
  operator reads off GitHub's billing page.
- **Unknown is a refusal**: when the API cannot be read and no
  ``--minutes-left`` is given, the pass does not start.
- **A public repo passes** (its standard runners are free), and says so.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol

from changeworks.bench.tasks import Task

ACCEPT_MINUTES = 20
ASK_MINUTES = 4
REFUSE_MINUTES = 2
INCLUDED_FREE = 2000

Runner = Callable[[Sequence[str]], tuple[int, str]]


def task_minutes(task: Task) -> int:
    """One run of ``task``, in Actions minutes (*est.*)."""
    meta = task.meta
    if meta.expected == "accept":
        return ACCEPT_MINUTES
    if meta.expected == "needs-info":
        unblocks = meta.follow_up is not None and not meta.follow_up.code
        return ASK_MINUTES + (ACCEPT_MINUTES if unblocks else 0)
    return REFUSE_MINUTES


def estimate(tasks: Iterable[Task], repeat: int = 1) -> int:
    return sum(task_minutes(t) for t in tasks) * max(1, repeat)


class ActionsBilling(Protocol):
    def repo(self, repo: str) -> dict[str, Any]: ...

    def minutes_left(self, owner: str, kind: str) -> int | None: ...


@dataclass(frozen=True)
class MinutesCheck:
    ok: bool
    estimate: int
    remaining: int | None
    detail: str


def check(
    billing: ActionsBilling,
    repo: str,
    needed: int,
    *,
    minutes_left: int | None = None,
) -> MinutesCheck:
    """Whether a pass needing ``needed`` minutes may start in ``repo``."""
    if minutes_left is not None:
        remaining: int | None = minutes_left
        source = "--minutes-left"
    else:
        info = billing.repo(repo)
        if not info.get("private", True):
            return MinutesCheck(
                True, needed, None, "public repo: standard runners are free"
            )
        owner = info.get("owner") or {}
        kind = "orgs" if owner.get("type") == "Organization" else "users"
        remaining = billing.minutes_left(str(owner.get("login", "")), kind)
        source = "GitHub billing"
    if remaining is None:
        return MinutesCheck(
            False,
            needed,
            None,
            "Actions minutes left are unknown (billing API not readable: "
            "`gh auth refresh -s user`, or pass --minutes-left N from "
            "GitHub's billing page)",
        )
    if remaining < needed:
        return MinutesCheck(
            False,
            needed,
            remaining,
            f"{remaining} minutes left ({source}) < {needed} estimated: "
            "run fewer tasks or wait for the next billing cycle",
        )
    return MinutesCheck(
        True,
        needed,
        remaining,
        f"{remaining} minutes left ({source}) >= {needed} estimated",
    )


class GhBilling:
    """:class:`ActionsBilling` through ``gh api``."""

    def __init__(
        self,
        run: Runner,
        *,
        included: int = INCLUDED_FREE,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.run = run
        self.included = included
        self.now = now

    def _get(self, path: str) -> tuple[int, Any]:
        code, text = self.run(["gh", "api", path])
        if code != 0:
            return code, text
        try:
            return 0, json.loads(text)
        except json.JSONDecodeError:
            return 1, None

    def repo(self, repo: str) -> dict[str, Any]:
        code, data = self._get(f"repos/{repo}")
        if code != 0 or not isinstance(data, dict):
            return {"private": True, "owner": {"login": repo.split("/")[0]}}
        return data

    def minutes_left(self, owner: str, kind: str) -> int | None:
        if not owner:
            return None
        code, data = self._get(f"/{kind}/{owner}/settings/billing/actions")
        if code == 0 and isinstance(data, dict):
            return legacy_left(data)
        today = self.now()
        code, data = self._get(
            f"/{kind}/{owner}/settings/billing/usage"
            f"?year={today.year}&month={today.month}"
        )
        if code == 0 and isinstance(data, dict):
            used = usage_minutes(data)
            return None if used is None else self.included - used
        return None


def legacy_left(data: dict[str, Any]) -> int | None:
    """Included minus used, from ``settings/billing/actions``."""
    try:
        return int(data["included_minutes"]) - int(data["total_minutes_used"])
    except KeyError, TypeError, ValueError:
        return None


def usage_minutes(data: dict[str, Any]) -> int | None:
    """Actions minutes used, from ``settings/billing/usage``."""
    rows = data.get("usageItems")
    if not isinstance(rows, list):
        return None
    total = 0.0
    for row in rows:
        if not isinstance(row, dict):
            continue
        if str(row.get("product", "")).lower() != "actions":
            continue
        if str(row.get("unitType", "")).lower() != "minutes":
            continue
        try:
            total += float(row.get("quantity") or 0)
        except TypeError, ValueError:
            return None
    return int(-(-total // 1))
