"""Factory-owned GitHub labels (DESIGN §3 "Labels").

DynamoDB is the truth; labels only mirror it. People add one label,
``factory:candidate``; every other label below is the factory's.

| Label                           | Meaning                               |
|---------------------------------|---------------------------------------|
| ``factory:candidate``           | added by a person; starts a run       |
| ``factory:triaged``             | triage started or re-started          |
| ``factory:needs-info``          | triage asked questions (one round)    |
| ``factory:rejected``            | refused; always with a ``reason:``    |
| ``factory:spec-ready``          | spec posted, waiting for Gate 1       |
| ``factory:approved``            | Gate 1 passed                         |
| ``factory:in-progress``         | implement / verify / review running   |
| ``factory:pr-open``             | draft PR open, CI or Gate 2 pending   |
| ``factory:done``                | merged                                |
| ``factory:closed``              | stopped without a merge (e.g. timeout)|
| ``factory:failed``              | stopped by an error or a run stop     |
| ``factory:paused``              | flag: the kill switch is on           |
| ``factory:throttled``           | flag: waiting for a plan-limit reset  |
| ``type:<class>``                | task class (``TASK_CLASSES``)         |
| ``risk:low|medium|high``        | risk tier                             |
| ``reason:R-*``                  | refusal code (``REFUSAL_CODES``)      |
| ``autonomy:supervised|docs``    | the repo's earned autonomy            |

Exactly one status label is wanted at a time; ``paused`` and
``throttled`` are flags beside it. Rules chosen here:

* The factory never adds or removes ``factory:candidate``; it is the
  person's signal (re-adding it starts a new run).
* Owned labels are every ``factory:`` label except the candidate, plus
  the catalogued values of ``type:``, ``risk:``, ``reason:`` and
  ``autonomy:``. A repo's own ``type:enhancement`` is left alone.
* Label names compare case-insensitively, as on GitHub.
* ``reason`` is required with ``rejected`` and refused with any other
  status. Classes, risks and refusal codes come from ``contract``.
* ``failed`` and ``closed`` can follow any non-terminal status;
  ``rejected``, ``done``, ``closed`` and ``failed`` are terminal, and a
  new run starts again at ``triaged`` (``current=None``).
"""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum

from changeworks.contract import Refusal, Risk, TaskClass

PREFIX = "factory:"
CANDIDATE = "factory:candidate"


class Status(StrEnum):
    TRIAGED = "triaged"
    NEEDS_INFO = "needs-info"
    REJECTED = "rejected"
    SPEC_READY = "spec-ready"
    APPROVED = "approved"
    IN_PROGRESS = "in-progress"
    PR_OPEN = "pr-open"
    DONE = "done"
    CLOSED = "closed"
    FAILED = "failed"


TERMINAL = frozenset(
    {Status.REJECTED, Status.DONE, Status.CLOSED, Status.FAILED}
)

_FORWARD: dict[Status | None, frozenset[Status]] = {
    None: frozenset({Status.TRIAGED}),
    Status.TRIAGED: frozenset(
        {Status.NEEDS_INFO, Status.REJECTED, Status.SPEC_READY}
    ),
    Status.NEEDS_INFO: frozenset({Status.TRIAGED, Status.REJECTED}),
    Status.SPEC_READY: frozenset({Status.APPROVED, Status.TRIAGED}),
    Status.APPROVED: frozenset({Status.IN_PROGRESS}),
    Status.IN_PROGRESS: frozenset({Status.PR_OPEN}),
    Status.PR_OPEN: frozenset({Status.DONE, Status.IN_PROGRESS}),
}

TRANSITIONS: Mapping[Status | None, frozenset[Status]] = {
    state: nexts | ({Status.FAILED, Status.CLOSED} if state else set())
    for state, nexts in _FORWARD.items()
} | {state: frozenset() for state in TERMINAL}

TASK_CLASSES = tuple(TaskClass)
RISKS = tuple(Risk)
AUTONOMY = ("supervised", "docs")
REFUSAL_CODES = tuple(Refusal)

PAUSED = "factory:paused"
THROTTLED = "factory:throttled"
STATUS_LABELS = frozenset(PREFIX + s for s in Status)
TYPE_LABELS = frozenset("type:" + c for c in TASK_CLASSES)
RISK_LABELS = frozenset("risk:" + r for r in RISKS)
REASON_LABELS = frozenset("reason:" + r for r in REFUSAL_CODES)
AUTONOMY_LABELS = frozenset("autonomy:" + a for a in AUTONOMY)
CATALOGUE = (
    STATUS_LABELS
    | {PAUSED, THROTTLED}
    | TYPE_LABELS
    | RISK_LABELS
    | REASON_LABELS
    | AUTONOMY_LABELS
)


def status_label(status: Status | str) -> str:
    """``factory:<status>``."""
    return PREFIX + Status(status)


def is_owned(label: str) -> bool:
    """True if the factory may remove ``label``."""
    low = label.casefold()
    if low == CANDIDATE:
        return False
    if low.startswith(PREFIX):
        return True
    return low in {c.casefold() for c in CATALOGUE}


def can_move(current: Status | str | None, new: Status | str) -> bool:
    """True if ``current -> new`` is a legal status change."""
    key = None if current is None else Status(current)
    return Status(new) in TRANSITIONS[key]


def labels_for(
    status: Status | str,
    *,
    task_class: str | None = None,
    risk: str | None = None,
    reason: str | None = None,
    autonomy: str | None = None,
    paused: bool = False,
    throttled: bool = False,
) -> set[str]:
    """The full set of factory labels an item in ``status`` should carry."""
    status = Status(status)
    wanted = {status_label(status)}
    if (status is Status.REJECTED) != (reason is not None):
        raise ValueError("reason is required with rejected, and only then")
    if reason is not None:
        wanted.add(_pick("reason", reason, REFUSAL_CODES))
    if task_class is not None:
        label = _pick("type", task_class, TASK_CLASSES)
        wanted.add(label.replace("/", "-"))
    if risk is not None:
        wanted.add(_pick("risk", risk, RISKS))
    if autonomy is not None:
        wanted.add(_pick("autonomy", autonomy, AUTONOMY))
    if paused:
        wanted.add(PAUSED)
    if throttled:
        wanted.add(THROTTLED)
    return wanted


def diff_labels(
    current: set[str], wanted: set[str]
) -> tuple[set[str], set[str]]:
    """``(add, remove)`` to move ``current`` to ``wanted``.

    Only owned labels are ever removed; ``wanted`` may hold owned
    labels only.
    """
    foreign = {w for w in wanted if not is_owned(w)}
    if foreign:
        raise ValueError(f"not factory-owned: {sorted(foreign)}")
    have = {c.casefold() for c in current}
    want = {w.casefold() for w in wanted}
    add = {w for w in wanted if w.casefold() not in have}
    remove = {c for c in current if is_owned(c) and c.casefold() not in want}
    return add, remove


def _pick(namespace: str, value: str, allowed: tuple[str, ...]) -> str:
    if value not in allowed:
        raise ValueError(f"unknown {namespace}: {value!r}")
    return f"{namespace}:{value}"
