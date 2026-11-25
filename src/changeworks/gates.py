"""The two human gates and the merge decision (DESIGN §2.2 steps 9-11,
§2.3).

Gate 1 (spec): a comment ``/changeworks approve <spec8>``. Gate 2 (change):
a PR review ``approved`` bound to the verified head. Both are valid only
from a login on the factory-side allowlist with write+ permission.

Everything here is pure: inputs in, a result out. Callers read class,
``auto_merge`` and approvals from the table, never from execution input.

Rules decided here (DESIGN is silent):

- **Command format.** The whole comment body, stripped of surrounding
  whitespace, must be exactly ``/changeworks approve <8 lowercase hex>``.
  Anything else (extra text, uppercase hex, a longer prefix) is not an
  approval; people are told the exact form.
- **Logins** compare case-insensitively (GitHub logins are unique without
  regard to case). Permission must be one of ``write``, ``maintain``,
  ``admin``; ``triage``, ``read`` and ``none`` are refused.
- **SHAs and tree hashes** are lowercased and must be 40 or 64 hex
  characters; anything malformed fails closed.
- **Review state** compares case-insensitively (webhooks send
  ``approved``, the REST API ``APPROVED``).
- **Check order** in ``merge_decision``: tree mismatch (``needs_human``),
  then head moved (refuse, 409), then base moved (re-verify; the caller
  counts it as a round), then the docs auto-merge path, then Gate 2. Only
  ``"docs"`` in ``auto_merge`` is honoured, whatever else the list holds.
"""

from __future__ import annotations

import re
from collections.abc import Collection
from dataclasses import dataclass
from enum import StrEnum

from changeworks.untrusted import spec8

WRITE_PERMISSIONS = frozenset({"write", "maintain", "admin"})

_APPROVE = re.compile(r"^/changeworks approve ([0-9a-f]{8})$")
_HASH = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")


class Reason(StrEnum):
    OK = "ok"
    NOT_A_COMMAND = "not_a_command"
    NOT_ALLOWLISTED = "not_allowlisted"
    PERMISSION = "permission"
    HASH_MISMATCH = "hash_mismatch"
    ISSUE_EDITED = "issue_edited"
    NOT_APPROVED = "not_approved"
    STALE_COMMIT = "stale_commit"
    HEAD_MOVED = "head_moved"
    BAD_SHA = "bad_sha"
    TREE_MISMATCH = "tree_mismatch"


@dataclass(frozen=True)
class GateResult:
    ok: bool
    reason: Reason

    @classmethod
    def passed(cls) -> GateResult:
        return cls(True, Reason.OK)

    @classmethod
    def failed(cls, reason: Reason) -> GateResult:
        return cls(False, reason)


@dataclass(frozen=True)
class Comment:
    """An issue comment: who wrote it and what it says."""

    login: str
    body: str


@dataclass(frozen=True)
class Review:
    """A PR review: who, its state, and the commit it was left on."""

    login: str
    state: str
    commit_id: str


class MergeDecision(StrEnum):
    MERGE = "merge"
    WAIT_GATE2 = "wait_gate2"
    NEEDS_HUMAN = "needs_human"
    REVERIFY = "reverify"
    REFUSE_HEAD_MOVED = "refuse_head_moved"


def check_spec_approval(
    comment: Comment,
    *,
    allowlist: Collection[str],
    permission: str,
    spec_hash: str,
    issue_edited_after_spec: bool,
) -> GateResult:
    """Gate 1: is this comment a valid approval of this spec?"""
    match = _APPROVE.match(comment.body.strip())
    if match is None:
        return GateResult.failed(Reason.NOT_A_COMMAND)
    who = _who(comment.login, allowlist, permission)
    if who is not None:
        return who
    try:
        expected = spec8(spec_hash)
    except ValueError:  # a stored hash that isn't sha256 fails closed
        return GateResult.failed(Reason.HASH_MISMATCH)
    if match.group(1) != expected:
        return GateResult.failed(Reason.HASH_MISMATCH)
    if issue_edited_after_spec:
        return GateResult.failed(Reason.ISSUE_EDITED)
    return GateResult.passed()


def check_change_approval(
    review: Review,
    *,
    allowlist: Collection[str],
    permission: str,
    evidence_head_sha: str,
    pr_head_sha: str,
) -> GateResult:
    """Gate 2: approved, and ``commit_id`` = evidence head = PR head now."""
    if review.state.strip().casefold() != "approved":
        return GateResult.failed(Reason.NOT_APPROVED)
    who = _who(review.login, allowlist, permission)
    if who is not None:
        return who
    shas = [_sha(s) for s in (review.commit_id, evidence_head_sha)]
    head = _sha(pr_head_sha)
    if None in shas or head is None:
        return GateResult.failed(Reason.BAD_SHA)
    if shas[0] != shas[1]:
        return GateResult.failed(Reason.STALE_COMMIT)
    if head != shas[1]:
        return GateResult.failed(Reason.HEAD_MOVED)
    return GateResult.passed()


def tree_check(verified_tree: str, pushed_tree: str) -> GateResult:
    """Publish's check: the pushed commit's tree is the verified tree."""
    verified, pushed = _sha(verified_tree), _sha(pushed_tree)
    if verified is None or pushed is None:
        return GateResult.failed(Reason.BAD_SHA)
    if verified != pushed:
        return GateResult.failed(Reason.TREE_MISMATCH)
    return GateResult.passed()


def merge_decision(
    *,
    verified_tree: str,
    pushed_tree: str,
    verified_base_sha: str,
    base_sha_now: str,
    verified_head_sha: str,
    pr_head_sha: str,
    item_class: str,
    auto_merge: Collection[str],
    auto_merge_eligible: bool,
    change_approval: GateResult | None,
) -> MergeDecision:
    """What to do with a verified PR (§2.2 steps 9-11). Pure.

    ``change_approval`` is Gate 2's result for the current head, or None
    if no review has arrived yet.
    """
    if not tree_check(verified_tree, pushed_tree).ok:
        return MergeDecision.NEEDS_HUMAN
    head_then, head_now = _sha(verified_head_sha), _sha(pr_head_sha)
    if head_then is None or head_now is None or head_then != head_now:
        return MergeDecision.REFUSE_HEAD_MOVED
    base_then, base_now = _sha(verified_base_sha), _sha(base_sha_now)
    if base_then is None or base_now is None or base_then != base_now:
        return MergeDecision.REVERIFY
    if item_class == "docs" and "docs" in auto_merge and auto_merge_eligible:
        return MergeDecision.MERGE
    if change_approval is not None and change_approval.ok:
        return MergeDecision.MERGE
    return MergeDecision.WAIT_GATE2


def _who(
    login: str, allowlist: Collection[str], permission: str
) -> GateResult | None:
    allowed = {name.strip().casefold() for name in allowlist}
    if not login or login.strip().casefold() not in allowed:
        return GateResult.failed(Reason.NOT_ALLOWLISTED)
    if permission.strip().lower() not in WRITE_PERMISSIONS:
        return GateResult.failed(Reason.PERMISSION)
    return None


def _sha(value: str | None) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip().lower()
    return value if _HASH.match(value) else None
