"""Stage decision logic: what each Lambda decides (DESIGN §2.2, §2.3).

Each stage is a plain function over injected clients and the table, so
the Lambda handlers stay thin: build a :class:`~changeworks.github.client.
GitHubClient` and a table, call the stage with the event keys, return
its dict. A stage returns ``{"outcome": ...}`` plus short keys (a PR
number, a refusal code, a reason); bodies, patches and reports live in
the table, never in the execution's state (§2.1, MN-1).

The ``item`` key of every event is ``{"repo_id": int, "issue": int,
"execution": "W-<repoId>-<issue>-<n>"}`` (plus ``repo``, ``owner/name``,
when ingress knows it). Anything else in it is ignored: class, risk,
``auto_merge`` and approvals are always re-read from the table.

Key table (one DynamoDB table, string ``pk``/``sk``, TTL ``ttl``)
-----------------------------------------------------------------

| pk                          | sk                        | Written by    | Holds |
|-----------------------------|---------------------------|---------------|-------|
| ``DELIVERY#<deliveryId>``   | ``DELIVERY``              | ingress       | dedupe; ``ttl`` 7 days |
| ``ITEM#<repoId>#<issue>``   | ``META``                  | intake, spec, publish, merge, record | execution, status, class, risk, refusal, policy snapshot, flags |
|                             | ``COUNTER``               | ingress       | ``n``, the execution counter (conditional) |
|                             | ``TRIAGE``                | intake        | typed triage record, decision, questions, ``asked_at`` |
|                             | ``SPEC``                  | spec          | spec text, ``spec_hash``, ``spec8``, version, issue digest |
|                             | ``TOKEN#<gate>``          | gate          | task token (``gate1``, ``gate2``, ``ci``, ``needs_info``) |
|                             | ``APPROVAL#gate1``        | gate          | ``login``, ``spec_hash``, ``at`` |
|                             | ``APPROVAL#gate2``        | gate          | ``login``, ``state``, ``commit_id``, ``at`` |
|                             | ``PR``                    | publish, merge| PR number, branch, verified head/tree/base, changed paths |
|                             | ``MERGE``                 | merge         | merge SHA, auto or approver, ``merged_at`` |
| ``RUN#<execution>``         | ``RESERVATION``           | ledger        | the ledger ``Reservation`` |
|                             | ``ATTEMPT#<n>``           | report (implement) | patch, ``spec_hash``, usage, engine, model, billing, ``paid_usd``, ``list_usd`` |
|                             | ``VERIFY#<n>#<round>``    | report (verify)| outcome, ``tree``, ``base_sha``, checks, holdouts, tests |
|                             | ``REVIEW#<n>#<round>``    | report (verify), review | ``raw`` model output; parsed ``record``, outcome |
|                             | ``PUBLISH#<n>#<round>``   | publish       | push result, tree check, PR, check run |
|                             | ``RECORD``                | record        | the run's final record (stop, status, cost) |
| ``REPO#<repoId>``           | ``AUTONOMY``              | monitor       | ``RepoAutonomy`` (``auto_merge``) |
|                             | ``MERGE#<pr:08d>``        | merge         | an autonomy ``Merge`` (escape watch) |
| ``READY#<repoId>``          | ``<sha>``                 | prepare       | readiness ``level`` and signs at that SHA |
|                             | ``LATEST``                | prepare       | the same, for the newest SHA audited |
| ``HOLDOUT#<repoId>``        | ``SET#<sha>``             | seed          | holdout tests (holdout-fetch only) |
| ``HOLDOUT#<execution>``     | ``NONCE#<nonce>``         | dispatch      | a single-use verify nonce; ``USED#<nonce>`` (if absent) consumes it |
| ``LEDGER#usd`` / ``LEDGER#runs`` / ``LEDGER#settled`` | see ``state/ledger.py`` | ledger, record | budgets |

``<n>`` is the implement attempt (1, 2, ...) and ``<round>`` the CI
round from the execution state, both unpadded decimals.

Rules decided here (the design is silent):

- **Read-modify-write without a lock.** ``TableLike`` offers get, put
  and the ledger's transaction only, so stages update an item by
  reading it, merging fields and putting it back. That is safe because
  one execution is the only writer of its ``ITEM#``/``RUN#`` items and
  Step Functions runs its states one at a time; ingress owns
  ``COUNTER`` and uses a conditional put.
- **A new execution resets ``META``** (status, class, risk, refusal,
  flags) the first time intake sees it; older ``SPEC``/``PR`` items are
  ignored because each carries the execution that wrote it.
- **Branch** for an execution is ``changeworks/issue-<issue>-<n>``.
- **Model output is stored, never returned**, and model calls are
  injected as ``(prompt, json_schema) -> text`` callables.
- **Paused**: stages that call a model check the kill switch first;
  where the state machine has a ``paused`` branch the stage returns
  ``{"outcome": "paused"}``, elsewhere it raises :class:`StagePaused`.
- **Timestamps** are UTC ISO 8601 strings; stages take ``now`` so tests
  are deterministic.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, datetime
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict, Field

from changeworks.github.client import (
    Issue,
    IssueComment,
    PullRequest,
    PullReview,
    PushResult,
)
from changeworks.state.table import TableLike

ModelCall = Callable[[str, str], str]
"""``(prompt, json_schema) -> raw model text``: a tool-less model call."""

META = "META"
COUNTER = "COUNTER"
TRIAGE = "TRIAGE"
SPEC = "SPEC"
PR = "PR"
MERGE = "MERGE"
RESERVATION = "RESERVATION"
RECORD = "RECORD"
AUTONOMY = "AUTONOMY"
LATEST = "LATEST"
CHECK_RUN_NAME = "changeworks/verify"
MAX_ATTEMPTS_SCANNED = 50

_EXECUTION_RE = re.compile(r"^W-(\d+)-(\d+)-(\d+)$")


class StageError(Exception):
    """A stage cannot run: its inputs in the table are missing or bad."""


class StagePaused(StageError):
    """The kill switch is on before a model stage with no paused path."""


class InvalidModelOutput(StageError):
    """A model's output does not fit its record; nothing was stored."""


def item_pk(repo_id: int, issue: int) -> str:
    return f"ITEM#{repo_id}#{issue}"


def run_pk(execution: str) -> str:
    return f"RUN#{execution}"


def repo_pk(repo_id: int) -> str:
    return f"REPO#{repo_id}"


def ready_pk(repo_id: int) -> str:
    return f"READY#{repo_id}"


#: Readiness signs a person measures (runtime and governance, §3); the
#: audit reads 1-8 from files and can never see these.
RUNTIME_SIGNS = range(9, 17)


def runtime_signs(value: Any) -> dict[int, bool]:
    """Signs 9-16 from a readiness record's ``runtime_signs`` field.

    The record stores them as ``{"9": true, ...}`` (string keys, as JSON
    and DynamoDB maps need); anything else (missing, not a map, a key
    outside 9-16, a non-bool value) is dropped, never guessed.
    """
    if not isinstance(value, Mapping):
        return {}
    found: dict[int, bool] = {}
    for key, ok in value.items():
        try:
            number = int(key)
        except TypeError, ValueError:
            continue
        if number in RUNTIME_SIGNS and isinstance(ok, bool):
            found[number] = ok
    return dict(sorted(found.items()))


def token_sk(gate: str) -> str:
    return f"TOKEN#{gate}"


def approval_sk(gate: str) -> str:
    return f"APPROVAL#{gate}"


def attempt_sk(attempt: int) -> str:
    return f"ATTEMPT#{_positive(attempt)}"


def verify_sk(attempt: int, round_: int) -> str:
    return f"VERIFY#{_positive(attempt)}#{_round(round_)}"


def review_sk(attempt: int, round_: int) -> str:
    return f"REVIEW#{_positive(attempt)}#{_round(round_)}"


def publish_sk(attempt: int, round_: int) -> str:
    return f"PUBLISH#{_positive(attempt)}#{_round(round_)}"


def merge_history_sk(pr: int) -> str:
    return f"MERGE#{_positive(pr):08d}"


class ItemRef(BaseModel):
    """The ``item`` keys of an event. Extra keys are ignored, by design."""

    model_config = ConfigDict(frozen=True, extra="ignore")

    repo_id: int = Field(gt=0)
    issue: int = Field(gt=0)
    execution: str
    repo: str | None = None

    @classmethod
    def from_event(cls, item: Mapping[str, Any]) -> ItemRef:
        ref = cls.model_validate(dict(item))
        match = _EXECUTION_RE.match(ref.execution)
        if match is None or (int(match[1]), int(match[2])) != (
            ref.repo_id,
            ref.issue,
        ):
            raise ValueError(
                f"execution {ref.execution!r} is not W-{ref.repo_id}-"
                f"{ref.issue}-<n>"
            )
        if int(match[3]) < 1:
            raise ValueError("execution counter starts at 1")
        return ref

    @property
    def n(self) -> int:
        match = _EXECUTION_RE.match(self.execution)
        assert match is not None
        return int(match[3])

    @property
    def pk(self) -> str:
        return item_pk(self.repo_id, self.issue)

    @property
    def run(self) -> str:
        return run_pk(self.execution)

    @property
    def branch(self) -> str:
        return f"changeworks/issue-{self.issue}-{self.n}"


class GitHub(Protocol):
    """The calls stages make; :class:`GitHubClient` provides them."""

    def get_issue(self, number: int) -> Issue: ...
    def list_comments(self, number: int) -> list[IssueComment]: ...
    def add_labels(self, number: int, labels: Iterable[str]) -> None: ...
    def remove_label(self, number: int, label: str) -> None: ...
    def create_comment(self, number: int, body: str) -> int: ...
    def collaborator_permission(self, login: str) -> str: ...
    def default_branch(self) -> str: ...
    def get_file(self, path: str, ref: str) -> str | None: ...
    def branch_sha(self, branch: str) -> str: ...
    def commit_tree(self, sha: str) -> str: ...
    def push_patch(
        self, base_sha: str, branch: str, patch: str, message: str
    ) -> PushResult: ...
    def open_pull_for(self, branch: str) -> PullRequest | None: ...
    def create_draft_pr(
        self, head: str, base: str, title: str, body: str
    ) -> PullRequest: ...
    def update_pr_body(self, number: int, body: str) -> None: ...
    def mark_ready_for_review(self, node_id: str) -> None: ...
    def request_review(
        self, number: int, reviewers: Iterable[str]
    ) -> None: ...
    def create_check_run(
        self,
        head_sha: str,
        name: str,
        conclusion: str,
        title: str,
        summary: str,
        external_id: str = "",
    ) -> int: ...
    def get_pull(self, number: int) -> PullRequest: ...
    def list_reviews(self, number: int) -> list[PullReview]: ...
    def merge_pull(self, number: int, sha: str, title: str = "") -> str: ...


def utc_now() -> datetime:
    return datetime.now(UTC)


def iso(moment: datetime) -> str:
    if moment.tzinfo is None:
        raise ValueError("timestamps must be timezone-aware")
    return moment.astimezone(UTC).isoformat().replace("+00:00", "Z")


def parse_iso(value: str) -> datetime:
    return datetime.fromisoformat(value)


def get_fields(table: TableLike, pk: str, sk: str) -> dict[str, Any]:
    """The item's fields (without keys), or {} if absent."""
    item = table.get(pk, sk)
    if item is None:
        return {}
    return {k: v for k, v in item.items() if k not in ("pk", "sk")}


def update(table: TableLike, pk: str, sk: str, **fields: Any) -> None:
    """Merge ``fields`` into an item (see "Read-modify-write" above)."""
    item = table.get(pk, sk) or {"pk": pk, "sk": sk}
    item.update(fields)
    table.put(item)


def replace(table: TableLike, pk: str, sk: str, **fields: Any) -> None:
    """Write an item with exactly ``fields``."""
    table.put({"pk": pk, "sk": sk, **fields})


def meta_for(table: TableLike, ref: ItemRef) -> dict[str, Any]:
    """This execution's ``META`` fields; {} if they belong to another."""
    meta = get_fields(table, ref.pk, META)
    return meta if meta.get("execution") == ref.execution else {}


def outcome(name: str, **keys: Any) -> dict[str, Any]:
    """A stage result: the outcome plus short keys (None values dropped)."""
    result: dict[str, Any] = {"outcome": name}
    result.update({k: v for k, v in keys.items() if v is not None})
    return result


def _positive(value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"must be a positive int: {value!r}")
    return value


def _round(value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"round must be an int >= 0: {value!r}")
    return value
