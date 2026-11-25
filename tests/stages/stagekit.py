"""A fake GitHub and table seeds for the stage tests (no network)."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

from changeworks.github.client import (
    HeadMoved,
    Issue,
    IssueComment,
    PullRequest,
    PullReview,
    PushResult,
    parse_patch,
)
from changeworks.stages import (
    AUTONOMY,
    META,
    PR,
    SPEC,
    approval_sk,
    attempt_sk,
    item_pk,
    ready_pk,
    repo_pk,
    review_sk,
    run_pk,
    verify_sk,
)
from changeworks.state.table import TableLike

REPO_ID = 501
ISSUE = 7
EXECUTION = "W-501-7-1"
ITEM = {
    "repo_id": REPO_ID,
    "issue": ISSUE,
    "execution": EXECUTION,
    "repo": "acme/quillstack",
}
PK = item_pk(REPO_ID, ISSUE)
RUN = run_pk(EXECUTION)
BRANCH = "changeworks/issue-7-1"
NOW = datetime(2026, 11, 25, 10, 0, tzinfo=UTC)

BASE = "b" * 40
NEW_BASE = "d" * 40
HEAD = "c" * 40
OTHER_HEAD = "e" * 40
TREE = "a" * 40
OTHER_TREE = "f" * 40
SPEC_HASH = "1a2b3c4d" + "0" * 56

POLICY = """\
[factory]
check_script = "scripts/check.sh"
protected_paths = ["migrations/**"]

[triage]
medium = ["invoice"]
high = ["payment gateway"]

[budgets.bug]
files = 4
lines = 200
usd = 0.10

[stages]
whatever = "unknown tables are ignored"
"""

BUG_BODY = """\
### Steps to reproduce

1. Run `quill invoice --total 0`

### Expected behaviour

Exit code 0 and an empty invoice.

### Actual behaviour

ZeroDivisionError.
"""

DOCS_PATCH = """\
diff --git a/docs/usage.md b/docs/usage.md
index 3b18e51..a0c1d2e 100644
--- a/docs/usage.md
+++ b/docs/usage.md
@@ -1,2 +1,2 @@
 # Usage
-old
+new
"""

BUG_PATCH = """\
diff --git a/src/quill/invoice.py b/src/quill/invoice.py
index 1..2 100644
--- a/src/quill/invoice.py
+++ b/src/quill/invoice.py
@@ -1 +1 @@
-x = 1 / total
+x = 1 / total if total else 0
"""


def triage_json(**overrides: Any) -> str:
    record = {
        "verdict": "accept",
        "task_class": "bug",
        "risk": "low",
        "refusal": None,
        "summary": "invoice --total 0 crashes",
        "questions": [],
    }
    record.update(overrides)
    return json.dumps(record)


def spec_json(**overrides: Any) -> str:
    draft = {
        "title": "Handle a zero total",
        "end_state": "quill invoice --total 0 exits 0 with an empty invoice.",
        "acceptance": ["exit code 0", "no traceback"],
        "evidence": [
            {"name": "repro", "command": "uv run pytest tests/test_zero.py"},
            {"name": "suite", "command": "scripts/check.sh"},
        ],
        "only_touch": ["src/quill/invoice.py", "tests/test_zero.py"],
        "out_of_scope": ["currency rounding"],
        "stop_conditions": ["the fix needs a schema change"],
    }
    draft.update(overrides)
    return json.dumps(draft)


class FakeGitHub:
    """Just enough GitHub for the stages; every call is logged."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...]]] = []
        self.issue = Issue(
            number=ISSUE,
            title="invoice --total 0 crashes",
            body=BUG_BODY,
            state="open",
            author="outsider",
            updated_at=NOW,
            labels=(),
        )
        self.labels: set[str] = {"factory:candidate", "bug-report"}
        self.comments: list[IssueComment] = []
        self.posted: list[str] = []
        self.default = "main"
        self.branches: dict[str, str] = {"main": BASE}
        self.files: dict[tuple[str, str], str] = {
            ("factory.toml", "main"): POLICY
        }
        self.trees: dict[str, str] = {HEAD: TREE}
        self.permissions: dict[str, str] = {"maintainer": "write"}
        self.push_tree = TREE
        self.push_head = HEAD
        self.pr: PullRequest | None = None
        self.pr_body = ""
        self.reviews: list[PullReview] = []
        self.merge_error: Exception | None = None
        self.merged_sha: str | None = None
        self.check_runs: list[tuple[str, str]] = []

    def names(self) -> list[str]:
        return [name for name, _ in self.calls]

    def _log(self, name: str, *args: Any) -> None:
        self.calls.append((name, args))

    # issues
    def get_issue(self, number: int) -> Issue:
        self._log("get_issue", number)
        return replace(self.issue, labels=tuple(sorted(self.labels)))

    def list_comments(self, number: int) -> list[IssueComment]:
        self._log("list_comments", number)
        return list(self.comments)

    def add_labels(self, number: int, labels: Any) -> None:
        labels = set(labels)
        if labels:
            self._log("add_labels", number, tuple(sorted(labels)))
            self.labels |= labels

    def remove_label(self, number: int, label: str) -> None:
        self._log("remove_label", number, label)
        self.labels.discard(label)

    def create_comment(self, number: int, body: str) -> int:
        self._log("create_comment", number)
        self.posted.append(body)
        return 9000 + len(self.posted)

    def collaborator_permission(self, login: str) -> str:
        self._log("collaborator_permission", login)
        return self.permissions.get(login, "none")

    # contents and refs
    def default_branch(self) -> str:
        self._log("default_branch")
        return self.default

    def get_file(self, path: str, ref: str) -> str | None:
        self._log("get_file", path, ref)
        return self.files.get((path, ref))

    def branch_sha(self, branch: str) -> str:
        self._log("branch_sha", branch)
        return self.branches[branch]

    def commit_tree(self, sha: str) -> str:
        self._log("commit_tree", sha)
        return self.trees[sha]

    # publish
    def push_patch(
        self, base_sha: str, branch: str, patch: str, message: str
    ) -> PushResult:
        self._log("push_patch", base_sha, branch)
        parse_patch(patch)  # PatchError like the real client
        self.branches[branch] = self.push_head
        self.trees[self.push_head] = self.push_tree
        if self.pr is not None and self.pr.head_ref == branch:
            self.pr = replace(self.pr, head_sha=self.push_head)
        return PushResult(branch, base_sha, self.push_head, self.push_tree)

    def open_pull_for(self, branch: str) -> PullRequest | None:
        self._log("open_pull_for", branch)
        if self.pr is not None and self.pr.head_ref == branch:
            return self.pr if self.pr.state == "open" else None
        return None

    def create_draft_pr(
        self, head: str, base: str, title: str, body: str
    ) -> PullRequest:
        self._log("create_draft_pr", head, base)
        self.pr = PullRequest(
            number=12,
            node_id="PR_node12",
            state="open",
            draft=True,
            merged=False,
            head_sha=self.branches[head],
            head_ref=head,
            base_ref=base,
            html_url="https://github.com/acme/quillstack/pull/12",
        )
        self.pr_body = body
        return self.pr

    def update_pr_body(self, number: int, body: str) -> None:
        self._log("update_pr_body", number)
        self.pr_body = body

    def mark_ready_for_review(self, node_id: str) -> None:
        self._log("mark_ready_for_review", node_id)
        assert self.pr is not None
        self.pr = replace(self.pr, draft=False)

    def request_review(self, number: int, reviewers: Any) -> None:
        self._log("request_review", number, tuple(sorted(reviewers)))

    def create_check_run(
        self,
        head_sha: str,
        name: str,
        conclusion: str,
        title: str,
        summary: str,
        external_id: str = "",
    ) -> int:
        self._log("create_check_run", head_sha, name, conclusion)
        self.check_runs.append((head_sha, conclusion))
        return 88001

    # merge
    def get_pull(self, number: int) -> PullRequest:
        self._log("get_pull", number)
        assert self.pr is not None
        return self.pr

    def list_reviews(self, number: int) -> list[PullReview]:
        self._log("list_reviews", number)
        return list(self.reviews)

    def merge_pull(self, number: int, sha: str, title: str = "") -> str:
        self._log("merge_pull", number, sha)
        if self.merge_error is not None:
            raise self.merge_error
        assert self.pr is not None
        if sha != self.pr.head_sha:
            raise HeadMoved(409, "Head branch was modified.")
        self.merged_sha = "9" * 40
        self.pr = replace(self.pr, state="closed", merged=True)
        return self.merged_sha


def approve_review(
    login: str = "maintainer", commit: str = HEAD
) -> PullReview:
    return PullReview(1, login, "APPROVED", commit, NOW)


# --- table seeds ---------------------------------------------------------


def seed_ready(table: TableLike, level: int = 3, sk: str = BASE) -> None:
    table.put({"pk": ready_pk(REPO_ID), "sk": sk, "level": level})


def seed_accepted(
    table: TableLike,
    task_class: str = "bug",
    risk: str = "medium",
    **extra: Any,
) -> None:
    table.put(
        {
            "pk": PK,
            "sk": META,
            "execution": EXECUTION,
            "status": "triaged",
            "class": task_class,
            "risk": risk,
            "refusal": None,
            "default_branch": "main",
            "policy": {
                "check_script": "scripts/check.sh",
                "protected_paths": ["migrations/**"],
                "budget": {
                    "files": 4,
                    "lines": 200,
                    "turns": 40,
                    "minutes": 30,
                    "usd": "0.10",
                    "ci_rounds": 2,
                },
            },
            **extra,
        }
    )


def seed_verified(
    table: TableLike,
    *,
    patch: str = BUG_PATCH,
    attempt: int = 1,
    round_: int = 0,
    tree: str = TREE,
    base: str = BASE,
    outcome: str = "pass",
    spec_hash: str = SPEC_HASH,
) -> None:
    """Spec approved at Gate 1, an implement attempt, a passing verify."""
    table.put(
        {
            "pk": PK,
            "sk": SPEC,
            "execution": EXECUTION,
            "spec_hash": SPEC_HASH,
            "spec8": SPEC_HASH[:8],
            "version": 1,
            "draft": {"title": "Handle a zero total"},
        }
    )
    table.put(
        {
            "pk": PK,
            "sk": approval_sk("gate1"),
            "login": "maintainer",
            "spec_hash": SPEC_HASH,
        }
    )
    table.put(
        {
            "pk": RUN,
            "sk": attempt_sk(attempt),
            "patch": patch,
            "spec_hash": spec_hash,
            "engine": "claude-code",
            "model": "claude-haiku-5-5",
            "billing_mode": "subscription",
            "paid_usd": 0,
            "list_usd": "0.041",
        }
    )
    table.put(
        {
            "pk": RUN,
            "sk": verify_sk(attempt, round_),
            "outcome": outcome,
            "tree": tree,
            "base_sha": base,
            "checks": [{"name": "scripts/check.sh", "ok": True}],
            "holdouts": {"passed": 3, "total": 3},
            "tests": {"before": 120, "after": 121},
        }
    )


def seed_published(
    table: TableLike,
    *,
    task_class: str = "bug",
    risk: str = "medium",
    paths: list[str] | None = None,
    head: str = HEAD,
    tree: str = TREE,
    base: str = BASE,
) -> None:
    seed_accepted(table, task_class, risk, status="pr-open")
    table.put(
        {
            "pk": PK,
            "sk": PR,
            "execution": EXECUTION,
            "number": 12,
            "node_id": "PR_node12",
            "branch": BRANCH,
            "base_ref": "main",
            "head_sha": head,
            "verified_tree": tree,
            "verified_base_sha": base,
            "changed_paths": paths or ["src/quill/invoice.py"],
            "attempt": 1,
            "round": 0,
        }
    )


def open_pr(gh: FakeGitHub, *, head: str = HEAD, draft: bool = True) -> None:
    gh.pr = PullRequest(
        number=12,
        node_id="PR_node12",
        state="open",
        draft=draft,
        merged=False,
        head_sha=head,
        head_ref=BRANCH,
        base_ref="main",
        html_url="https://github.com/acme/quillstack/pull/12",
    )


def seed_autonomy(table: TableLike, auto_merge: list[str]) -> None:
    table.put(
        {
            "pk": repo_pk(REPO_ID),
            "sk": AUTONOMY,
            "repo": str(REPO_ID),
            "auto_merge": auto_merge,
            "fingerprint": {
                "engine": "claude-code",
                "model_id": "claude-haiku-5-5",
                "prompt_hash": "p1",
                "billing_route": "plan",
            },
            "counting_since": "2026-10-01T00:00:00Z",
        }
    )


def seed_gate2(
    table: TableLike, login: str = "maintainer", commit: str = HEAD
) -> None:
    table.put(
        {
            "pk": PK,
            "sk": approval_sk("gate2"),
            "login": login,
            "state": "approved",
            "commit_id": commit,
        }
    )


def seed_review_raw(
    table: TableLike, raw: str | None, attempt: int = 1, round_: int = 0
) -> None:
    item: dict[str, Any] = {"pk": RUN, "sk": review_sk(attempt, round_)}
    if raw is not None:
        item["raw"] = raw
    table.put(item)
