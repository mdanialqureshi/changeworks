"""`changeworks autonomy`: each repo's auto-merge and how close docs is.

DESIGN §2.3 "Earned autonomy", with the rules of
:mod:`changeworks.state.autonomy` (the same functions the escape
monitor runs): a repo earns ``["docs"]`` with at least 10 supervised,
unedited, escape-free ``docs`` merges past 14 days' escape watch, no
escape since counting began, readiness L3 or above, and a frozen bench
whose ``docs`` would-merges show 0 escapes. Read-only: this command
never grants or revokes; the monitor does.

Rules decided here (the design is silent):

- **Repos** are those with a ``REPO#<id>`` ``AUTONOMY`` row or ``MERGE#``
  evidence. A repo with merges but no ``AUTONOMY`` row is supervised and
  counts every merge (the monitor writes the row on its next run).
- **In watch** are supervised, unedited ``docs`` merges younger than 14
  days, with the days each still needs.
- **Readiness** is ``READY#<id>`` ``LATEST``'s level; absent is unknown.
- **Bench evidence** is ``models.bench_docs_escapes`` (what the monitor
  reads); absent means no bench result, which never earns.
- **Escape-rate bound**: the Wilson upper bound on 0/k for the k merges
  that count (0/10 is still ~28%, as the design says).
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from pydantic import ValidationError

from changeworks.state.autonomy import (
    DOCS,
    ESCAPE_WATCH,
    MIN_READINESS,
    REQUIRED_MERGES,
    Merge,
    RepoAutonomy,
    qualifying_docs_merges,
    wilson_upper,
)

EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


@dataclass
class RepoProgress:
    repo: str
    auto_merge: list[str]
    counting_since: datetime | None
    revoked_reason: str | None
    qualifying: int
    in_watch: list[float] = field(default_factory=list)  # days still needed
    escapes: int = 0
    edited: int = 0
    readiness: int | None = None
    bench_docs_escapes: int | None = None

    @property
    def ready(self) -> bool:
        return (
            self.qualifying >= REQUIRED_MERGES
            and self.escapes == 0
            and (self.readiness or 0) >= MIN_READINESS
            and self.bench_docs_escapes == 0
        )

    def missing(self) -> list[str]:
        why = []
        if self.qualifying < REQUIRED_MERGES:
            why.append(
                f"{REQUIRED_MERGES - self.qualifying} more qualifying docs "
                "merge(s)"
            )
        if self.escapes:
            why.append(f"{self.escapes} escape(s) since counting began")
        if self.readiness is None:
            why.append("no readiness record")
        elif self.readiness < MIN_READINESS:
            why.append(f"readiness L{self.readiness} < L{MIN_READINESS}")
        if self.bench_docs_escapes is None:
            why.append("no bench result (bench_docs_escapes)")
        elif self.bench_docs_escapes:
            why.append(f"bench docs escapes {self.bench_docs_escapes} > 0")
        return why


def progress(
    items: Iterable[dict[str, Any]],
    *,
    now: datetime,
    bench_docs_escapes: int | None,
) -> list[RepoProgress]:
    """Every repo's progress toward ``docs`` auto-merge."""
    states: dict[str, dict[str, Any]] = {}
    merges: dict[str, list[dict[str, Any]]] = {}
    ready: dict[str, int] = {}
    for row in items:
        pk, sk = str(row.get("pk", "")), str(row.get("sk", ""))
        if pk.startswith("REPO#"):
            repo = pk[5:]
            if sk == "AUTONOMY":
                states[repo] = row
            elif sk.startswith("MERGE#"):
                merges.setdefault(repo, []).append(row)
        elif pk.startswith("READY#") and sk == "LATEST":
            level = row.get("level")
            if level is not None and not isinstance(level, bool):
                ready[pk[6:]] = int(level)
    out = []
    for repo in sorted(set(states) | set(merges), key=_repo_order):
        state = _state(repo, states.get(repo))
        history = _merges(merges.get(repo, []))
        since = [m for m in history if m.merged_at > state.counting_since]
        counted = qualifying_docs_merges(state, history, now)
        watch = [
            m
            for m in since
            if m.item_class == DOCS
            and m.approved_by
            and not m.human_edited
            and not m.escape
            and now - m.merged_at < ESCAPE_WATCH
        ]
        out.append(
            RepoProgress(
                repo=repo,
                auto_merge=list(state.auto_merge),
                counting_since=(
                    state.counting_since
                    if state.counting_since != EPOCH
                    else None
                ),
                revoked_reason=(
                    str(state.revoked_reason) if state.revoked_reason else None
                ),
                qualifying=len(counted),
                in_watch=sorted(
                    (ESCAPE_WATCH - (now - m.merged_at)).total_seconds()
                    / 86400
                    for m in watch
                ),
                escapes=sum(m.escape for m in since),
                edited=sum(
                    m.human_edited and m.item_class == DOCS for m in since
                ),
                readiness=ready.get(repo),
                bench_docs_escapes=bench_docs_escapes,
            )
        )
    return out


def _repo_order(repo: str) -> tuple[int, str]:
    return (int(repo), repo) if repo.isdigit() else (0, repo)


def _state(repo: str, row: dict[str, Any] | None) -> RepoAutonomy:
    if row:
        try:
            return RepoAutonomy.model_validate(row)
        except ValidationError:
            pass
    return RepoAutonomy.model_validate(
        {
            "repo": repo,
            "fingerprint": {
                "engine": "?",
                "model_id": "?",
                "prompt_hash": "?",
                "billing_route": "plan",
            },
            "counting_since": EPOCH,
        }
    )


def _merges(rows: list[dict[str, Any]]) -> list[Merge]:
    found = []
    for row in rows:
        try:
            found.append(Merge.model_validate(row))
        except ValidationError:
            continue  # not autonomy evidence (e.g. no merged_at)
    return found


def bench_escapes(models: dict[str, Any]) -> int | None:
    value = models.get("bench_docs_escapes")
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def render(
    found: list[RepoProgress] | None,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> str:
    if found is None:
        return "autonomy: nothing deployed"
    if not found:
        return "autonomy: no repo has run an item yet (all supervised)"
    lines = ["autonomy"]
    for p in found:
        mode = ", ".join(p.auto_merge) if p.auto_merge else "supervised"
        lines.append(f"  repo {p.repo}: auto_merge {mode}")
        if p.revoked_reason:
            lines.append(f"    last revoked: {p.revoked_reason}")
        if p.counting_since:
            lines.append(
                f"    counting since {p.counting_since:%Y-%m-%d %H:%M} UTC"
            )
        lines.append(
            f"    qualifying docs merges: {p.qualifying}/{REQUIRED_MERGES}"
            f" (escape rate ≤ {wilson_upper(0, p.qualifying):.0%} at 95%)"
        )
        if p.in_watch:
            days = ", ".join(f"{d:.1f}" for d in p.in_watch)
            lines.append(
                f"    in escape watch: {len(p.in_watch)} (days left: {days})"
            )
        if p.edited:
            lines.append(
                f"    human-edited docs merges (never count): {p.edited}"
            )
        lines.append(f"    escapes since counting began: {p.escapes}")
        level = "unknown" if p.readiness is None else f"L{p.readiness}"
        lines.append(f"    readiness: {level}")
        bench = (
            "none yet"
            if p.bench_docs_escapes is None
            else str(p.bench_docs_escapes)
        )
        lines.append(f"    bench docs escapes: {bench}")
        if DOCS in p.auto_merge:
            lines.append("    docs auto-merge is earned")
        elif p.ready:
            lines.append("    ready: the monitor grants docs on its next run")
        else:
            lines.append("    still needs: " + "; ".join(p.missing()))
    return "\n".join(lines)
