"""Earned autonomy per repo (DESIGN §2.3, "Earned autonomy"; §2.2 step 12).

Each repo starts supervised, ``auto_merge = []``, held in the factory's
table (``REPO#``), never in the target repo. It earns ``["docs"]`` when

(a) at least 10 supervised ``docs`` merges on that repo were approved
    with no human edit, each with 14 days of escape watch and 0 escapes,
    and
(b) the frozen bench's ``docs`` would-merges show 0 escapes.

It loses it, back to zero, on any escape, readiness below L3, or a new
engine, model ID, prompt hash or billing route.

Rules decided here (DESIGN is silent):

- **"Back to zero" resets the count.** A revocation sets
  ``counting_since`` to the revocation time; only merges after it count
  toward the next 10. A revocation also resets the count when the repo is
  still supervised (an escape at merge 5 starts the count again).
- **Which merges count.** ``class == "docs"``, on this repo, merged after
  ``counting_since``, approved at Gate 2 (``approved_by`` set; auto-merges
  never count), ``human_edited`` false, and merged at least 14 days before
  ``now``. A human-edited merge simply does not count; it does not reset.
- **Escapes block earning.** Any escape (any class) on this repo since
  ``counting_since`` blocks earning; the daily monitor should also call
  :func:`enforce`, which revokes and resets the count.
- **Bench evidence is required.** ``bench_docs_escapes`` of ``None`` (no
  bench result yet) never earns; only exactly 0 does.
- **Readiness** is an int level (3 means L3); below 3 revokes.
- **Order of revocation reasons:** escape, readiness, then engine, model
  ID, prompt hash, billing route; the first that applies is recorded.
- Only ``"docs"`` is ever earned in v1.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import timedelta
from enum import StrEnum

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from changeworks.core.stats import wilson
from changeworks.state.ledger import Route

DOCS = "docs"
REQUIRED_MERGES = 10
ESCAPE_WATCH = timedelta(days=14)
MIN_READINESS = 3


class RevokeReason(StrEnum):
    ESCAPE = "escape"
    READINESS = "readiness"
    ENGINE = "engine"
    MODEL_ID = "model_id"
    PROMPT_HASH = "prompt_hash"
    BILLING_ROUTE = "billing_route"


class Fingerprint(BaseModel):
    """What produced the evidence; a change in any field revokes."""

    model_config = ConfigDict(frozen=True)

    engine: str
    model_id: str
    prompt_hash: str
    billing_route: Route


class Merge(BaseModel):
    """One merged factory PR, as the record stage and escape monitor see it.

    ``class`` is a Python keyword, so the field is ``item_class`` with the
    alias ``class``.
    """

    model_config = ConfigDict(frozen=True, populate_by_name=True)

    repo: str
    item_class: str = Field(alias="class")
    approved_by: str | None
    human_edited: bool
    merged_at: AwareDatetime
    escape: bool = False


class RepoAutonomy(BaseModel):
    """The ``REPO#`` record. Immutable; changes return a new copy."""

    model_config = ConfigDict(frozen=True)

    repo: str
    auto_merge: list[str] = Field(default_factory=list)
    fingerprint: Fingerprint
    counting_since: AwareDatetime
    earned_at: AwareDatetime | None = None
    revoked_reason: RevokeReason | None = None

    @classmethod
    def start(
        cls, repo: str, fingerprint: Fingerprint, now: AwareDatetime
    ) -> RepoAutonomy:
        """A newly installed repo: supervised, counting from ``now``."""
        return cls(repo=repo, fingerprint=fingerprint, counting_since=now)

    def revoke(
        self,
        reason: RevokeReason,
        now: AwareDatetime,
        fingerprint: Fingerprint | None = None,
    ) -> RepoAutonomy:
        """Back to ``[]`` and back to zero; adopt a new fingerprint if
        given (it is what later evidence will be gathered under)."""
        return self.model_copy(
            update={
                "auto_merge": [],
                "counting_since": now,
                "earned_at": None,
                "revoked_reason": RevokeReason(reason),
                "fingerprint": fingerprint or self.fingerprint,
            }
        )


def revocation_reason(
    state: RepoAutonomy,
    *,
    fingerprint: Fingerprint,
    readiness: int,
    escape: bool,
) -> RevokeReason | None:
    """The first revocation trigger that applies, or None."""
    if escape:
        return RevokeReason.ESCAPE
    if readiness < MIN_READINESS:
        return RevokeReason.READINESS
    old = state.fingerprint
    if fingerprint.engine != old.engine:
        return RevokeReason.ENGINE
    if fingerprint.model_id != old.model_id:
        return RevokeReason.MODEL_ID
    if fingerprint.prompt_hash != old.prompt_hash:
        return RevokeReason.PROMPT_HASH
    if Route(fingerprint.billing_route) != Route(old.billing_route):
        return RevokeReason.BILLING_ROUTE
    return None


def enforce(
    state: RepoAutonomy,
    *,
    fingerprint: Fingerprint,
    readiness: int,
    escape: bool,
    now: AwareDatetime,
) -> RepoAutonomy:
    """Revoke (and adopt ``fingerprint``) if any trigger applies."""
    reason = revocation_reason(
        state, fingerprint=fingerprint, readiness=readiness, escape=escape
    )
    if reason is None:
        return state
    return state.revoke(reason, now, fingerprint)


def qualifying_docs_merges(
    state: RepoAutonomy, merges: Iterable[Merge], now: AwareDatetime
) -> list[Merge]:
    """Supervised, unedited, escape-free docs merges past 14 days' watch."""
    return [
        m
        for m in _since(state, merges)
        if m.item_class == DOCS
        and m.approved_by
        and not m.human_edited
        and not m.escape
        and now - m.merged_at >= ESCAPE_WATCH
    ]


def earn_docs(
    state: RepoAutonomy,
    merges: Iterable[Merge],
    bench_docs_escapes: int | None,
    now: AwareDatetime,
) -> RepoAutonomy:
    """Grant ``["docs"]`` if both conditions hold; otherwise unchanged."""
    if DOCS in state.auto_merge:
        return state
    if bench_docs_escapes is None or bench_docs_escapes != 0:
        return state
    merges = list(merges)
    if any(m.escape for m in _since(state, merges)):
        return state
    if len(qualifying_docs_merges(state, merges, now)) < REQUIRED_MERGES:
        return state
    return state.model_copy(update={"auto_merge": [DOCS], "earned_at": now})


def wilson_upper(k: int, n: int, z: float = 1.96) -> float:
    """Upper Wilson bound on an escape rate: 0/10 is ~0.28, not 0."""
    return wilson(k, n, z)[1]


def _since(state: RepoAutonomy, merges: Iterable[Merge]) -> list[Merge]:
    return [
        m
        for m in merges
        if m.repo == state.repo and m.merged_at > state.counting_since
    ]
