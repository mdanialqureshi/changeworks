"""Intake: policy, readiness, code checks, then triage (DESIGN §2.2 step 2).

Order, cheapest and most certain first; the first refusal wins and no
model is called after a code refusal:

1. Kill switch (a model may be called) → ``paused``.
2. Policy: ``factory.toml`` read from the **default branch** at its
   current head, never from a PR or feature branch.
3. Readiness: ``READY#<repoId>`` at that head SHA, else ``LATEST``.
4. Code checks on the issue text (title, body, and on a re-entry the
   replies): hidden characters, then the code risk floor.
5. Triage: one tool-less model call on fenced text, validated as a
   :class:`~changeworks.stages.triage.TriageRecord`, then
   :func:`~changeworks.stages.triage.decide`.

Outcomes, as ``pipeline/asl.py``'s ``Triaged`` choice expects:
``accept``, ``needs_info``, ``reject`` (with ``refusal``) or
``paused``. A re-entry after ``needs_info`` that is still unclear is
``reject`` ``R-AMBIGUOUS``.

Rules decided here (the design is silent):

- **factory.toml shape.** ``[factory] check_script`` (default
  ``scripts/check.sh``) and ``protected_paths`` (globs added to §2.4's);
  the template's shape (``templates/factory.toml``: ``[repo]
  check_script`` and top-level ``must_not_touch``) is read the same way,
  and a budget's ``tokens`` is accepted (the engine reads it);
  ``[triage] medium/high`` (Day 17's floor words); ``[budgets.<class>]``
  with ``files``, ``lines``, ``turns`` (≤40), ``minutes`` (≤30), ``usd``
  (≤0.25) and ``ci_rounds`` (≤2), each capped by §2.6. Unknown tables
  are ignored (other milestones add their own); unknown keys inside the
  known ones are errors. Floats are read as Decimal.
- **No or unreadable policy** is ``R-NOT-READY``: the repo is not set
  up for the factory.
- **Readiness**: no record for the head SHA falls back to ``LATEST``
  (prepare audits inside the implement run, after intake); no record at
  all, or a level below 2, is ``R-NOT-READY``.
- **Hidden characters** (bidi overrides and isolates, Unicode tag
  characters) in any issue text are ``R-UNTRUSTED``: they exist to
  make text read differently to people and to models.
- **Code risk floor**: Day 17's ``floor`` over the policy words, raised
  to high by any token in the text that names a protected path (§2.4 or
  the policy's). High is refused ``R-HIGH-RISK`` before any model call.
- **Form sections** (§3 "Accept when"): when the body is an issue form
  (it has ``### `` headings), each required section of the class must
  be present and not ``_No response_``. A reply supplies a section with
  a ``### <name>`` heading or a ``<name>: ...`` line.
- **Replies** on a re-entry are the comments created after the
  questions were asked, by non-bots, at most five of at most 4,000
  characters each, all fenced as untrusted data.
- **Questions are stored, not posted.** ``TRIAGE.questions`` holds them;
  the gate Lambda posts the ask (:func:`needs_info_comment` renders it)
  when it stores the ``needs_info`` task token.
- ``META.policy`` snapshots the class budget and check script on
  accept, so spec, verify and publish use what triage saw.
"""

from __future__ import annotations

import re
import tomllib
from datetime import datetime
from decimal import Decimal
from pathlib import PurePosixPath
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from changeworks.contract import (
    Refusal,
    Risk,
    TaskClass,
    is_protected,
    is_unsafe,
)
from changeworks.core.factory.intake import TriageRules, floor
from changeworks.labels import Status
from changeworks.stages import (
    LATEST,
    META,
    TRIAGE,
    GitHub,
    ItemRef,
    ModelCall,
    get_fields,
    iso,
    outcome,
    parse_iso,
    ready_pk,
    replace,
    update,
    utc_now,
)
from changeworks.stages.record import mirror_labels
from changeworks.stages.triage import (
    TRIAGE_SCHEMA,
    TriageDecision,
    decide,
    parse_triage,
    triage_prompt,
)
from changeworks.state.killswitch import KillSwitch
from changeworks.state.table import TableLike

POLICY_PATH = "factory.toml"
MIN_READINESS = 2
MAX_REPLIES = 5
REPLY_CHARS = 4000
NO_RESPONSE = "_no response_"

_HIDDEN_RE = re.compile(r"[\u202a-\u202e\u2066-\u2069\U000e0000-\U000e007f]")
_TOKEN_RE = re.compile(r"[A-Za-z0-9_.*/-]+")
_HEADING_RE = re.compile(r"^###\s+(.+?)\s*$", re.MULTILINE)

FORM_SECTIONS: dict[TaskClass, tuple[tuple[str, ...], ...]] = {
    TaskClass.BUG: (
        ("Steps to reproduce",),
        ("Expected behaviour", "Expected behavior", "Expected"),
        ("Actual behaviour", "Actual behavior", "Actual"),
    ),
    TaskClass.TEST: (("Module",), ("Behaviour", "Behavior")),
    TaskClass.DOCS: (("Files",),),
    TaskClass.LINT_TYPES: (("Rule",),),
    TaskClass.DEPS_FIX: (("Bump PR", "Bump pull request"),),
    TaskClass.SMALL_FEATURE: (("Acceptance commands",),),
}
"""§3 "Accept when", as issue-form section headings (first is asked)."""


class PolicyError(ValueError):
    """``factory.toml`` is missing or does not fit :class:`Policy`."""


class ClassBudget(BaseModel):
    """``[budgets.<class>]``: per-class limits within §2.6's caps."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    files: int = Field(default=10, ge=1)
    lines: int = Field(default=400, ge=1)
    tokens: int | None = Field(default=None, ge=1)  # the engine's, §3
    turns: int = Field(default=40, ge=1, le=40)
    minutes: int = Field(default=30, ge=1, le=30)
    usd: Decimal = Field(default=Decimal("0.25"), gt=0, le=Decimal("0.25"))
    ci_rounds: int = Field(default=2, ge=0, le=2)


class Policy(BaseModel):
    """What intake and later stages read from ``factory.toml``."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    check_script: str = "scripts/check.sh"
    protected_paths: tuple[str, ...] = ()
    triage: TriageRules = TriageRules()
    budgets: dict[TaskClass, ClassBudget] = Field(default_factory=dict)

    @classmethod
    def from_toml(cls, text: str) -> Policy:
        try:
            data = tomllib.loads(text, parse_float=Decimal)
            factory = data.get("factory", {})
            repo = data.get("repo", {})
            if not isinstance(factory, dict) or not isinstance(repo, dict):
                raise PolicyError("[factory] and [repo] must be tables")
            own = factory.get("protected_paths", [])
            extra = data.get("must_not_touch", [])
            if not isinstance(own, list) or not isinstance(extra, list):
                raise PolicyError("protected paths must be lists")
            policy = cls(
                check_script=factory.get(
                    "check_script",
                    repo.get("check_script", "scripts/check.sh"),
                ),
                protected_paths=(*own, *extra),
                triage=data.get("triage", {}),
                budgets=data.get("budgets", {}),
            )
        except tomllib.TOMLDecodeError as exc:
            raise PolicyError(f"factory.toml is not TOML: {exc}") from exc
        except ValidationError as exc:
            first = exc.errors()[0]
            where = ".".join(map(str, first["loc"]))
            raise PolicyError(f"factory.toml {where}: {first['msg']}") from exc
        if is_unsafe(policy.check_script):
            raise PolicyError("check_script is not a safe path")
        return policy

    def budget(self, task_class: TaskClass) -> ClassBudget:
        return self.budgets.get(TaskClass(task_class), ClassBudget())

    def snapshot(self, task_class: TaskClass) -> dict[str, Any]:
        """What ``META.policy`` keeps for an accepted item."""
        return {
            "check_script": self.check_script,
            "protected_paths": list(self.protected_paths),
            "budget": self.budget(task_class).model_dump(),
        }


def has_hidden_characters(text: str) -> bool:
    return bool(_HIDDEN_RE.search(text))


def named_paths(text: str) -> set[str]:
    """Path-like tokens in ``text`` (contain ``/`` or ``.``), safe ones."""
    found = set()
    for token in _TOKEN_RE.findall(text):
        token = token.rstrip(".-")  # sentence punctuation
        if ("/" in token or "." in token) and not is_unsafe(token):
            found.add(token)
    return found


def code_floor(text: str, policy: Policy) -> Risk:
    """Day 17's word floor, raised to high by a named protected path."""
    risk = Risk(floor(text, policy.triage))
    for path in named_paths(text):
        if is_protected(path) or any(
            PurePosixPath(path).full_match(glob, case_sensitive=False)
            for glob in policy.protected_paths
        ):
            return Risk.HIGH
    return risk


def form_sections(body: str) -> dict[str, str]:
    """``### Heading`` sections of an issue form: heading -> content."""
    matches = list(_HEADING_RE.finditer(body))
    sections = {}
    for i, match in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(body)
        sections[match.group(1).casefold()] = body[match.end() : end].strip()
    return sections


def missing_sections(
    task_class: TaskClass | None, body: str, replies: list[str]
) -> list[str]:
    """Required form sections absent from an issue form (§3)."""
    if task_class is None:
        return []
    sections = form_sections(body)
    if not sections:
        return []  # not an issue form: the model judges free text
    reply_sections: dict[str, str] = {}
    for reply in replies:
        reply_sections.update(form_sections(reply))
    missing = []
    for names in FORM_SECTIONS[TaskClass(task_class)]:
        if not any(
            _filled(sections.get(n.casefold()))
            or _filled(reply_sections.get(n.casefold()))
            or _answered_inline(n, replies)
            for n in names
        ):
            missing.append(names[0])
    return missing


def readiness_level(
    table: TableLike, repo_id: int, head_sha: str
) -> int | None:
    """The readiness level at ``head_sha``, else the latest; None if none."""
    for sk in (head_sha, LATEST):
        fields = get_fields(table, ready_pk(repo_id), sk)
        if fields and "level" in fields:
            return int(fields["level"])
    return None


def needs_info_comment(questions: list[str]) -> str:
    """The ask the gate Lambda posts (questions are already cleaned)."""
    intro = (
        "Changeworks needs a little more before it can take this on. "
        "Please answer in a comment (one round of questions):"
    )
    lines = [intro, ""]
    lines += [f"{n}. {q}" for n, q in enumerate(questions, 1)]
    return "\n".join(lines) + "\n"


def intake(
    item: dict[str, Any],
    table: TableLike,
    gh: GitHub,
    *,
    triager: ModelCall,
    killswitch: KillSwitch | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Run intake for one execution; see the module docstring."""
    ref = ItemRef.from_event(item)
    when = now or utc_now()
    if killswitch is not None and killswitch.is_paused():
        return outcome("paused")

    meta = get_fields(table, ref.pk, META)
    if meta.get("execution") != ref.execution:
        replace(table, ref.pk, META, execution=ref.execution)
    previous = get_fields(table, ref.pk, TRIAGE)
    if previous.get("execution") != ref.execution:
        previous = {}
    asked_at = previous.get("asked_at")
    reentry = asked_at is not None

    issue = gh.get_issue(ref.issue)
    replies = _replies(gh, ref, asked_at) if reentry else []
    texts = [issue.title, issue.body, *replies]

    branch = gh.default_branch()
    head_sha = gh.branch_sha(branch)
    common = {
        "default_branch": branch,
        "policy_sha": head_sha,
        "issue_digest": issue.digest,
    }

    try:
        text = gh.get_file(POLICY_PATH, branch)
        if text is None:
            raise PolicyError("no factory.toml on the default branch")
        policy = Policy.from_toml(text)
    except PolicyError as exc:
        return _finish(
            table,
            gh,
            ref,
            when,
            _refuse(Refusal.R_NOT_READY, str(exc)),
            previous,
            reentry,
            common,
        )

    level = readiness_level(table, ref.repo_id, head_sha)
    common["readiness"] = level
    if level is None or level < MIN_READINESS:
        why = "no readiness record" if level is None else f"L{level} < L2"
        return _finish(
            table,
            gh,
            ref,
            when,
            _refuse(Refusal.R_NOT_READY, why),
            previous,
            reentry,
            common,
        )

    if any(has_hidden_characters(t) for t in texts):
        return _finish(
            table,
            gh,
            ref,
            when,
            _refuse(Refusal.R_UNTRUSTED, "hidden characters in the issue"),
            previous,
            reentry,
            common,
        )

    floor_risk = code_floor("\n".join(texts), policy)
    common["code_floor"] = floor_risk.value
    if floor_risk is Risk.HIGH:
        return _finish(
            table,
            gh,
            ref,
            when,
            _refuse(Refusal.R_HIGH_RISK, "the code risk floor is high"),
            previous,
            reentry,
            common,
        )

    raw = triager(
        triage_prompt(issue.title, issue.body, replies), TRIAGE_SCHEMA
    )
    record = parse_triage(raw)
    task_class = record.task_class if record is not None else None
    decision = decide(
        record,
        code_floor=floor_risk,
        readiness_level=level,
        missing_sections=missing_sections(task_class, issue.body, replies),
        reentry=reentry,
    )
    common["model_record"] = (
        record.model_dump(mode="json") if record is not None else None
    )
    common["model_output_valid"] = record is not None
    if decision.outcome == "accept":
        assert decision.task_class is not None
        common["policy"] = policy.snapshot(decision.task_class)
    return _finish(table, gh, ref, when, decision, previous, reentry, common)


def _refuse(refusal: Refusal, why: str) -> TriageDecision:
    """A code refusal before (or instead of) the model's answer."""
    risk = Risk.HIGH if refusal is Refusal.R_HIGH_RISK else Risk.LOW
    return TriageDecision("reject", None, risk, refusal, why=why)


_STATUS = {
    "accept": Status.TRIAGED,
    "needs_info": Status.NEEDS_INFO,
    "reject": Status.REJECTED,
}


def _finish(
    table: TableLike,
    gh: GitHub,
    ref: ItemRef,
    when: datetime,
    decision: TriageDecision,
    previous: dict[str, Any],
    reentry: bool,
    common: dict[str, Any],
) -> dict[str, Any]:
    asked_at = previous.get("asked_at")
    if decision.outcome == "needs_info" and not reentry:
        asked_at = iso(when)
    policy = common.pop("policy", None)
    replace(
        table,
        ref.pk,
        TRIAGE,
        execution=ref.execution,
        outcome=decision.outcome,
        task_class=_value(decision.task_class),
        risk=decision.risk.value,
        refusal=_value(decision.refusal),
        questions=list(decision.questions),
        why=decision.why,
        asked_at=asked_at,
        reentry=reentry,
        triaged_at=iso(when),
        **common,
    )
    fields: dict[str, Any] = {
        "status": _STATUS[decision.outcome].value,
        "class": _value(decision.task_class),
        "risk": decision.risk.value if decision.task_class else None,
        "refusal": _value(decision.refusal),
        "issue_digest": common.get("issue_digest"),
        "default_branch": common.get("default_branch"),
    }
    if policy is not None:
        fields["policy"] = policy
    update(table, ref.pk, META, **fields)
    mirror_labels(table, gh, ref)
    return outcome(decision.outcome, refusal=_value(decision.refusal))


def _replies(gh: GitHub, ref: ItemRef, asked_at: str) -> list[str]:
    since = parse_iso(asked_at)
    replies = [
        c.body[:REPLY_CHARS]
        for c in gh.list_comments(ref.issue)
        if not c.is_bot and c.created_at > since and c.body.strip()
    ]
    return replies[:MAX_REPLIES]


def _filled(content: str | None) -> bool:
    return bool(content) and content.strip().casefold() != NO_RESPONSE


def _answered_inline(name: str, replies: list[str]) -> bool:
    pattern = re.compile(
        rf"^\s*\**{re.escape(name)}\**\s*:\s*\S", re.IGNORECASE | re.MULTILINE
    )
    return any(pattern.search(reply) for reply in replies)


def _value(enum: Any) -> str | None:
    return None if enum is None else str(enum.value)
